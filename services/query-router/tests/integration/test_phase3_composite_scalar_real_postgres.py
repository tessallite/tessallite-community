"""Product-real scalar semantic-program execution on PostgreSQL.

The fixture uses one isolated catalog/source schema in the retained disposable
PostgreSQL database and the runtime database's application-role workarea.  It
drives the production ``_handle_execute`` branch: snapshot selection, child
binding/routing, source execution, UNLOGGED staging, PostgreSQL combination,
parent receipt publication, and response delivery.

The module is opt-in because it needs the process-only owner and runtime-role
DSNs for the retained disposable database.  It never uses SQLite as a source
or runtime substitute.
"""
from __future__ import annotations

import asyncio
import os
import json
import uuid
import sys
from collections.abc import Callable
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlparse

import pytest
from fastapi import FastAPI, HTTPException, Response
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, event, func, select, text
from sqlalchemy.exc import DBAPIError, ProgrammingError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from shared import source_introspection
from shared.artifact_location import quoted_artifact_table
from shared.auth.middleware import CurrentUser, get_current_user
from shared.auth.service_principal import (
    KPI_EVALUATOR_ROLE, KPI_SNAPSHOT_PRINCIPAL, create_service_access_token,
)
from shared.db import session as tenant_sessions
from shared.db.model_lock import acquire_model_definition_lock
from shared.db.session import evict_tenant_engine
from shared.tenant_reset import run_tenant_migrations
from shared.tests.real_pg import registered_tenant_authority
from shared.tests.artifact_binding_fixtures import record_aggregate_build_bindings
from shared.tests.schema_setup import empty_reused_schema
from shared.db.models import (
    AggregateColumn,
    AggregateDefinition,
    AggregateRefreshRun,
    DataSource,
    DataTarget,
    DataTag,
    ConformedDimension,
    Dimension,
    FactGroup,
    FactGroupDimensionBinding,
    FactGroupTableBinding,
    HierarchyDefinition,
    HierarchyLevel,
    HierarchyLevelAttribute,
    Join,
    Measure,
    Model,
    ModelColumn,
    ModelParameter,
    ModelTable,
    ModelVersion,
    NamedQuery,
    NamedSet,
    Project,
    ProjectConnection,
    ProjectCrossModelRecipe,
    QueryMissLog,
    QueryLog,
    RouteLog,
    Persona,
    PersonaTagRestriction,
    PocketDefinition,
    PocketPredicate,
    PocketRefreshRun,
    RowSecurityRule,
    UserAccessBinding,
    data_tag_columns,
)
from shared.db.runtime import (
    ExecutionReceipt,
    close_runtime_database,
    read_execution_receipt,
)
from shared.source_pool import close_all_pools, reset_pool_manager_state
from shared.semantic.ai_disclosure import result_values_may_reach_ai
from shared.db.runtime_workarea import (
    CAPACITY_ID,
    WorkareaCapacity,
    WorkareaBusy,
    WorkareaCapacityExceeded,
    WorkareaColumn,
    WorkareaGeneration,
    WorkareaGenerationState,
    WorkareaStateError,
    build_operand_relation,
    cleanup_due_workarea_generations,
    close_workarea_admission_for_model,
    finalize_workarea_generations,
    lookup_reusable_workarea_generation,
    read_workarea_generation,
    reserve_workarea_generation,
    wait_for_workarea,
    retire_workarea_generation,
)
from shared.db.runtime_workarea_contracts import quoted_relation, workarea_limits
from shared.model_snapshot.serialiser import snapshot_model
from shared.middleware.internal_bypass import internal_request_headers
from shared.aggregate_stats import STAT_SQL_TEMPLATES
from shared.semantic.aggregate_model_query import build_aggregate_model_query
from shared.semantic.grain_resolver import (
    ResolvedAggregateLayout,
    ResolvedGrainCol,
    ResolvedMeasureCol,
)
from shared.security.credential_crypto import encrypt_json
from shared.security.predicate_compiler import Principal
from src.api import routes
from src.params.named_list_resolver import record_named_list_caller
from src.semantic.binder import invalidate_aggregate_inventory
from src.semantic.snapshot_resolver import invalidate, reset_request_pins, resolve_deployed_shape

import src.api.named_query_execution as qr_named_query_execution
import src.api.query_cache as qr_query_cache
import src.api.query_execution as qr_query_execution
import src.api.query_observation as qr_query_observation
import src.api.routed_execution as qr_routed_execution
import src.rewrite.query_rewriter as qr_query_rewriter
import src.security.persona_gate as qr_persona_gate


_CATALOG_URL = os.environ.get("TESSALLITE_PHASE3_COMPOSITE_DB_URL", "").strip()
_RUNTIME_URL = os.environ.get("RUNTIME_DATABASE_URL", "").strip()
_CLEANUP_RUNTIME_URL = os.environ.get("TESSALLITE_CLEANUP_RUNTIME_DB_URL", "").strip()
# Keep tenant cleanup worker-specific even when an ad hoc xdist run shares one
# runtime database; CI also gives each worker a private runtime database.
_XDIST_WORKER = os.environ.get("PYTEST_XDIST_WORKER", "").strip()
_TENANT = (
    f"phase3-composite-tenant-{_XDIST_WORKER}"
    if _XDIST_WORKER
    else "phase3-composite-tenant"
)
_USER = "phase3-composite@example.test"
_ADMIN_PRINCIPAL = Principal.from_current_user(
    CurrentUser(_USER, _TENANT, _USER, role="tenant_admin"),
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.real_snapshot_resolver,
    pytest.mark.skipif(
        not _CATALOG_URL or not _RUNTIME_URL,
        reason=(
            "set TESSALLITE_PHASE3_COMPOSITE_DB_URL (catalog/source owner DSN) "
            "and RUNTIME_DATABASE_URL (runtime application-role DSN)"
        ),
    ),
]


def _source_credentials() -> bytes:
    parsed = urlparse(_CATALOG_URL.replace("+asyncpg", ""))
    return encrypt_json(
        {
            "host": parsed.hostname or "127.0.0.1",
            "port": parsed.port or 5432,
            "database": (parsed.path or "/").lstrip("/"),
            "user": parsed.username or "postgres",
            "password": parsed.password or "",
        }
    )


# Each xdist worker has process-local schema state and a private catalog and
# runtime database in CI. Cases can be scheduled independently across workers
# while each worker reuses and empties only its own schema between cases.
_PURGED_RETIRED_HISTORY = False
_SHARED_SCHEMA: str | None = None


@asynccontextmanager
async def _isolated_catalog():
    global _PURGED_RETIRED_HISTORY, _SHARED_SCHEMA
    # A prior interrupted opt-in run may leave this test namespace's
    # generations behind.  Retire only live rows for this fixture's tenant
    # before creating a new isolated catalog/source schema.  One owner-side
    # RETIRED purge per process keeps history from reaccumulating.
    if not _PURGED_RETIRED_HISTORY:
        await _purge_retired_generation_history()
        _PURGED_RETIRED_HISTORY = True
    await _retire_generations()
    # Migrate once per worker and retain the migration ledger when emptying
    # the catalog. Independent named-list sessions use normal tenant readiness.
    boot = create_async_engine(_CATALOG_URL, future=True)
    try:
        async with boot.begin() as conn:
            if _SHARED_SCHEMA is None:
                schema_prefix = f"phase3_comp_{uuid.uuid4().hex}"
                migrations = Path(__file__).resolve().parents[4] / "shared/db/migrations/alembic.ini"
                await conn.run_sync(lambda sync: run_tenant_migrations(schema_prefix, sync, alembic_ini=migrations))
                schema = f"{schema_prefix}_meta"
            else:
                schema = _SHARED_SCHEMA
                schema_prefix = schema.removesuffix("_meta")
                await empty_reused_schema(conn, schema, preserve_tables=("alembic_version",))
        _SHARED_SCHEMA = schema
    finally:
        await boot.dispose()

    # Keep the fixture's direct sessions for seeding and transaction tests.
    # Independent production reads resolve the same schema via the tenant row.
    engine = create_async_engine(_CATALOG_URL, future=True)

    @event.listens_for(engine.sync_engine, "checkout")
    def _set_search_path(dbapi_connection, _record, _proxy):  # noqa: ANN001
        cursor = dbapi_connection.cursor()
        cursor.execute(f'SET search_path TO "{schema}"')
        cursor.close()

    factory = async_sessionmaker(engine, expire_on_commit=False, info={"tenant_id": _TENANT})

    try:
        with pytest.MonkeyPatch.context() as authority:
            # Tenant connection details are normalized to the system database.
            # The fixture's registry and migrated schema share the catalog DB.
            authority.setattr(tenant_sessions, "settings", tenant_sessions.settings.model_copy(
                update={"SYSTEM_DATABASE_URL": _CATALOG_URL},
            ))
            async with registered_tenant_authority(
                _CATALOG_URL, authority, tenant_id=_TENANT, schema_prefix=schema_prefix,
            ):
                try:
                    yield factory, schema
                finally:
                    await evict_tenant_engine(_TENANT)
    finally:
        await _retire_generations()
        # The production runtime factory is process-local.  Close it while
        # this pytest function's event loop is still alive before the next
        # function receives a fresh loop.
        await close_runtime_database()
        # Source-pool connections otherwise accumulate across the opt-in
        # module and exhaust disposable max_connections mid-suite.
        try:
            await close_all_pools()
        finally:
            reset_pool_manager_state()
            await engine.dispose()


@pytest.fixture(autouse=True)
def _enable_optional_operand_reuse(monkeypatch):
    from shared.config.settings import get_settings

    monkeypatch.setattr(get_settings(), "RUNTIME_WORKAREA_PUBLISHED_REUSE_ENABLED", True)


@pytest.fixture(scope="module", autouse=True)
def _drop_shared_catalog():
    yield
    global _SHARED_SCHEMA
    schema, _SHARED_SCHEMA = _SHARED_SCHEMA, None
    if schema is None:
        return

    async def _drop() -> None:
        engine = create_async_engine(_CATALOG_URL, future=True)
        async with engine.begin() as conn:
            await conn.exec_driver_sql(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        await engine.dispose()

    asyncio.run(_drop())


async def _retire_generations() -> None:
    """Release this test's live workarea relations after each proof.

    Only non-RETIRED rows are eligible.  Selecting RETIRED history (hundreds
    of rows from prior opt-in runs) and re-calling retire on each was the
    dominant Phase 3 PG wall-clock cost (~6s per fixture enter/exit).
    Without a runtime database there is nothing to release (Bug-11650): the
    autouse teardown also runs after a test skipped for missing settings.
    """
    if not _RUNTIME_URL:
        return
    runtime_engine = create_async_engine(_RUNTIME_URL, future=True)
    runtime_factory = async_sessionmaker(runtime_engine, expire_on_commit=False)
    try:
        async with runtime_factory() as db:
            generations = list(
                (
                    await db.execute(
                        select(WorkareaGeneration).where(
                            WorkareaGeneration.tenant_id == _TENANT,
                            WorkareaGeneration.state != "RETIRED",
                        )
                    )
                ).scalars().all()
            )
        if not generations:
            return
        for generation in generations:
            await retire_workarea_generation(
                generation.generation_id,
                session_factory=runtime_factory,
            )
    finally:
        await runtime_engine.dispose()


async def _purge_retired_generation_history() -> None:
    """Owner-only cleanup of RETIRED rows for the test tenant.

    The runtime app role can SELECT/INSERT/UPDATE generations but not DELETE.
    Without this, RETIRED history accumulates across opt-in runs; a future
    filter regression would re-introduce the multi-minute retire tax.
    """
    if not _CATALOG_URL:
        return
    engine = create_async_engine(_CATALOG_URL, future=True)
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "DELETE FROM workarea.generations "
                    "WHERE tenant_id = :tenant_id AND state = 'RETIRED'"
                ),
                {"tenant_id": _TENANT},
            )
    finally:
        await engine.dispose()


async def _add_foreign_home_measure(factory, ids: SimpleNamespace) -> uuid.UUID:
    """Pin a home measure whose only operands are in other models."""
    home_measure_id = uuid.uuid4()
    async with factory() as db:
        previous_home = await db.get(Measure, ids.home_measure)
        if previous_home is not None:
            await db.delete(previous_home)
            await db.flush()
        recipe = await db.get(ProjectCrossModelRecipe, ids.recipe)
        program = dict(recipe.semantic_program)
        program["operands"] = [
            {**operand, "dimension_bindings": []}
            for operand in program["operands"][1:]
        ]
        program["combine"] = {
            "op": "div",
            "args": [
                {"ref": {"operand_id": str(ids.other_operand), "measure_id": str(ids.other_measure)}},
                {"ref": {"operand_id": str(ids.third_operand), "measure_id": str(ids.third_measure)}},
            ],
        }
        program["kind"] = "composite_measure"
        program["output"] = {
            "shape": "measure", "alignment": [],
            "columns": [{"name": "payback", "data_type": "numeric", "source": None}],
        }
        recipe.semantic_program = program
        db.add(Measure(
            id=home_measure_id, model_id=ids.root_model, name="payback",
            measure_type="composite", data_type="numeric", default_agg="sum",
            semantic_program_id=ids.recipe,
        ))
        await db.flush()
        version = await db.get(ModelVersion, ids.root_version)
        version.snapshot_json = await snapshot_model(ids.root_model, db)
        await db.commit()
    invalidate(ids.root_model)
    return home_measure_id


@pytest.mark.parametrize("direction,empty_value", [("DESC", "0"), ("ASC", "0"), ("DESC", "25"), ("ASC", "-15")])
async def test_composed_top_count_sorts_completed_values_with_warm_operands(direction, empty_value):
    """Bug-11261: gateway Top/BottomCount preserves empty-as-zero after combination."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(
            factory, schema, operator="add", output_shape="row_aligned", root_compatibility="rollup",
            root_rows=[{"r": 101, "v": -10}, {"r": 202, "v": None}, {"r": 303, "v": 20}],
            other_rows=[{"r": 101, "v": 0}, {"r": 202, "v": 0}, {"r": 303, "v": 0}],
        )
        request = _reuse_request(ids)
        request.raw_query += (
            f' ORDER BY COALESCE("combined_value", {empty_value}) {direction}, "shared_region" LIMIT 2'
        )
        values = {101: Decimal("-10"), 202: None, 303: Decimal("20")}
        expected = sorted(
            values, key=lambda region: values[region] if values[region] is not None else Decimal(empty_value),
            reverse=direction == "DESC",
        )[:2]
        first = await _execute(factory, ids, principal=None, request=request)
        second = await _execute(factory, ids, principal=None, request=request)
        for response in (first, second):
            assert response.rows == [
                {"shared_region": region, "combined_value": values[region]} for region in expected
            ]
            assert response.columns == ["shared_region", "combined_value"]
            receipt = await _read_runtime_parent_receipt(response, ids)
            assert receipt.payload["request"]["order_coalesce"] == [empty_value, None]
        assert first.receipt_id != second.receipt_id


@pytest.mark.parametrize("direction", ["DESC", "ASC"])
@pytest.mark.parametrize("member_only", [False, True])
async def test_generated_top_bottom_list_ranks_unshown_composite_measure(direction, member_only):
    """Bug-11858: generated list SQL ranks governed values and returns only members."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed_same_model_sales_budget(factory, schema)
        await _clear_published_semantic_programs(factory, ids)
        await _add_variance_composite(factory, ids)
        async with factory() as db:
            await db.execute(text(
                f'UPDATE "{schema}".phase3_orders_fact SET value = -value '
                'WHERE sales_region_key = 101'
            ))
            await db.execute(text(
                f'INSERT INTO "{schema}".phase3_orders_fact (sales_region_key, value) '
                'VALUES (303, NULL)'
            ))
            await db.execute(text(
                f'INSERT INTO "{schema}".phase3_payments_fact (budget_region_code, value) '
                'VALUES (303, 0)'
            ))
            await db.commit()
            expected = (await db.execute(text(
                'SELECT a.k AS shared_region FROM '
                f'(SELECT sales_region_key AS k, SUM(value) AS v FROM "{schema}".phase3_orders_fact '
                'GROUP BY sales_region_key) a FULL JOIN '
                f'(SELECT budget_region_code AS k, SUM(value) AS v FROM "{schema}".phase3_payments_fact '
                'GROUP BY budget_region_code) b ON a.k = b.k '
                f'ORDER BY COALESCE(a.v - b.v, 0) {direction} LIMIT 2'
            ))).mappings().all()
        request = routes.ExecuteRequest(
            model_id=str(ids.root_model), protocol="jdbc",
            raw_query=(
                'SELECT "shared_region" FROM "phase3orders" GROUP BY "shared_region" '
                f'ORDER BY COALESCE("variance", 0) {direction} LIMIT 2'
            ) if member_only else (
                'SELECT "shared_region" FROM "phase3orders" GROUP BY "shared_region" '
                f'ORDER BY COALESCE(SUM("variance"), 0) {direction} LIMIT 2'
            ),
        )
        for _ in range(2):
            answer = await _execute(factory, ids, principal=None, request=request)
            assert answer.columns == ["shared_region"]
            assert answer.rows == [dict(row) for row in expected]
            assert [row["shared_region"] for row in answer.rows] == (
                [202, 303] if direction == "DESC" else [101, 303]
            )


@pytest.mark.parametrize("builder_type,probe", [
    ("topN", 'SELECT region FROM phase3orders '
     'GROUP BY region ORDER BY COALESCE(value, 0) DESC LIMIT 1'),
    ("filter", 'SELECT region FROM phase3orders '
     'GROUP BY region HAVING value > 40 LIMIT 1001'),
    ("sql_query", 'SELECT region, SUM(value) AS total FROM phase3orders GROUP BY region'),
])
async def test_recorded_list_probes_resolve_generated_members_and_refuse_freehand_columns(builder_type, probe):
    """Current one-column probes work in a migrated tenant (Bug-17452).

    Free-hand multi-column SQL is refused.
    """
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", root_rows=[
            {"r": "GB", "v": 100}, {"r": "FR", "v": 30},
        ])
        async with factory() as db:
            rule = await db.get(RowSecurityRule, ids.root_rule)
            rule.is_enabled = False
            db.add(NamedSet(
                model_id=ids.root_model, name="TopRegions", expression="", list_type="sql_fixed",
                builder_definition={
                    "type": builder_type, "data_type": "string", "members": ["FR"],
                    "entity": "region", "measure": "value", "count": 1,
                    **({"conditions": [{"field": "value", "operator": ">", "value": 40}]}
                       if builder_type == "filter" else {"query": probe} if builder_type == "sql_query" else {}),
                    "refresh_context": {"probe_sql": probe},
                },
            ))
            await db.flush()
            version = await db.get(ModelVersion, ids.root_version)
            version.snapshot_json = await snapshot_model(ids.root_model, db)
            await db.commit()
        invalidate(ids.root_model)
        request = routes.ExecuteRequest(
            model_id=str(ids.root_model), protocol="jdbc", force_route="source",
            raw_query='SELECT region FROM phase3orders WHERE region IN (@TopRegions) GROUP BY region',
        )
        if builder_type == "sql_query":
            with pytest.raises(HTTPException, match="exactly one column") as refused:
                await _execute(factory, ids, principal=None, request=request)
            assert refused.value.status_code == 400
        else:
            answer = await _execute(factory, ids, principal=None, request=request)
            assert answer.columns == ["region"]
            assert answer.rows == [{"region": "GB"}]


@pytest.mark.parametrize("aggregation", ["sum", "avg", "p50"])
@pytest.mark.parametrize("derivation", ["rank", "threshold"])
async def test_member_only_list_uses_the_reports_declared_group_value(aggregation, derivation):
    """The query owner completes unshown values, returning one member column."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", root_rows=[
            {"r": "A", "v": 1}, {"r": "A", "v": 1}, {"r": "A", "v": 100},
            {"r": "B", "v": 30}, {"r": "B", "v": 30},
        ])
        async with factory() as db:
            (await db.get(RowSecurityRule, ids.root_rule)).is_enabled = False
            (await db.get(Measure, ids.root_measure)).default_agg = aggregation
            (await db.get(ModelVersion, ids.root_version)).snapshot_json = await snapshot_model(ids.root_model, db)
            await db.commit()
        invalidate(ids.root_model)
        suffix = "ORDER BY COALESCE(value,0) DESC LIMIT 1" if derivation == "rank" else "HAVING value > 10 LIMIT 1001"
        request = routes.ExecuteRequest(model_id=str(ids.root_model), protocol="jdbc",
            raw_query='SELECT region FROM phase3orders GROUP BY region ' + suffix)
        answer = await _execute(factory, ids, principal=None, request=request)
        expected = (["B"] if aggregation == "p50" else ["A"]) if derivation == "rank" else (
            ["B"] if aggregation == "p50" else ["A", "B"])
        assert answer.columns == ["region"]
        assert sorted(row["region"] for row in answer.rows) == expected
        # End-user nested SQL keeps DBMS row-value semantics. The list-owner
        # fix must not silently turn a nested bare column into an aggregate.
        nested = routes.ExecuteRequest(model_id=str(ids.root_model), protocol="jdbc",
            raw_query='SELECT m.member FROM (SELECT region AS member,value AS v1 '
                      'FROM phase3orders GROUP BY region) AS m ORDER BY m.v1 DESC LIMIT 1')
        with pytest.raises(HTTPException) as refused:
            await _execute(factory, ids, principal=None, request=nested)
        assert refused.value.status_code == 422
        assert "neither grouped nor aggregated" in str(refused.value.detail)


@pytest.mark.parametrize("recorded_only", [False, True])
async def test_calculated_list_members_are_computed_under_the_callers_row_security(recorded_only):
    """Stored global winners never substitute for the caller's rows (Bug-17452)."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", root_rows=[
            {"r": "EMEA", "v": 100}, {"r": "APAC", "v": 1000},
        ])
        sql = 'SELECT region FROM phase3orders GROUP BY region ORDER BY COALESCE(value,0) DESC LIMIT 1'
        async with factory() as db:
            await acquire_model_definition_lock(db, ids.root_model)
            private_column = uuid.uuid4()
            db.add(ModelColumn(
                id=private_column, model_table_id=ids.root_table, column_name="private_region",
                data_type="text", is_hidden=True,
            ))
            await db.flush()
            db.add(Dimension(
                model_id=ids.root_model, name="private_region", source_column_id=private_column,
            ))
            definition = {"type": "topN", "data_type": "string", "entity": "region", "measure": "value",
                          "count": 1, "members": ["APAC"],
                          **({"refresh_context": {"probe_sql": sql}} if recorded_only else {"saved_query": sql})}
            db.add(NamedSet(model_id=ids.root_model, name="ChosenRegions", expression="", list_type="sql_fixed",
                            builder_definition=definition))
            db.add(NamedSet(
                model_id=ids.root_model, name="PrivateRegions", expression="", list_type="sql_fixed",
                builder_definition={
                    "type": "fixedMembers", "data_type": "string", "dimension": "private_region",
                    "members": ["APAC"],
                },
            ))
            db.add(NamedSet(
                model_id=ids.root_model, name="AuthoredRegions", expression="", list_type="sql_fixed",
                builder_definition={
                    "type": "fixedMembers", "data_type": "string", "dimension": "region",
                    "members": ["EMEA"],
                },
            ))
            db.add(NamedSet(
                model_id=ids.root_model, name="PrivateCalculated", expression="", list_type="sql_fixed",
                builder_definition={
                    "type": "sql_query", "data_type": "string",
                    "saved_query": "SELECT DISTINCT private_region FROM phase3orders",
                },
            ))
            await db.flush()
            (await db.get(ModelVersion, ids.root_version)).snapshot_json = await snapshot_model(ids.root_model, db)
            await db.commit()
        invalidate(ids.root_model)
        principal = Principal(user_identity=_USER, roles=frozenset({"tenant_admin"}))
        # The lists are deployed drafts: the routes serve them to the tenant
        # administrator once its persona resolution records the caller.
        record_named_list_caller(ids.root_model, CurrentUser(_USER, _TENANT, _USER, role="tenant_admin"))
        async with factory() as db:
            catalogue = await routes._build_deployed_named_objects(
                str(ids.root_model), db, principal=principal,
            )
        assert [(item.name, item.sql_usable, item.member_count) for item in catalogue.named_sets] == [
            ("AuthoredRegions", True, 1),
            ("ChosenRegions", True, None),
        ]
        def request_for(name):
            return routes.ExecuteRequest(
                model_id=str(ids.root_model), protocol="jdbc",
                raw_query=f"SELECT region,value FROM phase3orders WHERE region IN (@{name}) GROUP BY region",
            )

        for name in ("ChosenRegions", "AuthoredRegions"):
            answer = await _execute(factory, ids, principal=principal, request=request_for(name))
            assert answer.rows == [{"region": "EMEA", "value": Decimal("100")}]
            assert str(ids.root_rule) in answer.security_rules_applied
            async with factory() as db:
                validate = await routes._handle_validate(
                    request_for(name), db, principal=principal,
                    current_user=CurrentUser(_USER, _TENANT, _USER, role="tenant_admin"),
                )
            assert validate.ok, validate.errors

        refusals = []
        for name in ("PrivateRegions", "PrivateCalculated", "AbsentRegions"):
            with pytest.raises(HTTPException) as execute:
                await _execute(factory, ids, principal=principal, request=request_for(name))
            async with factory() as db:
                with pytest.raises(HTTPException) as explain:
                    await routes._handle_explain(request_for(name), db, principal=principal)
                validate = await routes._handle_validate(request_for(name), db, principal=principal)
            assert not validate.ok
            refusals.append((
                execute.value.status_code, str(execute.value.detail).replace(name, "<name>"),
                explain.value.status_code, str(explain.value.detail).replace(name, "<name>"),
                [detail.replace(name, "<name>") for detail in validate.errors],
            ))
        assert refusals[0] == refusals[1] == refusals[2]

        relation_refusals = []
        for name in ("AuthoredRegions", "PrivateRegions", "AbsentRegions"):
            reference = request_for(name).model_copy(update={"raw_query": f"SELECT * FROM @{name}"})
            with pytest.raises(HTTPException) as refused:
                await _execute(factory, ids, principal=principal, request=reference)
            relation_refusals.append((
                refused.value.status_code, str(refused.value.detail).replace(name, "<name>"),
            ))
        assert "can only be used inside IN" in relation_refusals[0][1]
        assert relation_refusals[1] == relation_refusals[2]


async def test_default_sql_catalogue_binds_named_queries_for_model_authors(monkeypatch):
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add")
        async with factory() as db:
            await acquire_model_definition_lock(db, ids.root_model)
            (await db.get(RowSecurityRule, ids.root_rule)).is_enabled = False
            await db.execute(text("ALTER TABLE phase3_orders_fact ADD COLUMN private_region text"))
            hidden_column = ModelColumn(
                id=uuid.uuid4(), model_table_id=ids.root_table, column_name="private_region",
                data_type="text", is_hidden=True,
            )
            db.add(hidden_column)
            await db.flush()
            db.add(Dimension(model_id=ids.root_model, name="private_region", source_column_id=hidden_column.id))
            db.add(UserAccessBinding(user_identity=_USER, role="modeler", project_id=ids.project))
            db.add_all([
                NamedQuery(model_id=ids.root_model, name=name,
                           definition_sql=f"SELECT {field} FROM phase3orders")
                for name, field in (("Regions", "region"), ("PrivateRegions", "private_region"))
            ])
            await db.flush()
            (await db.get(ModelVersion, ids.root_version)).snapshot_json = await snapshot_model(ids.root_model, db)
            await db.commit()
        invalidate(ids.root_model)

        async def tenant_db(_tenant):
            reset_request_pins()
            async with factory() as db:
                yield db

        monkeypatch.setattr(routes._owner_db_session, "get_tenant_db", tenant_db)
        app = FastAPI()
        app.include_router(routes.router)
        app.dependency_overrides[get_current_user] = lambda: CurrentUser(
            _USER, _TENANT, _USER, role="member", roles=["member"],
        )
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://router") as client:
            catalogue = await client.get(f"/models/{ids.root_model}/named-objects")
        assert catalogue.status_code == 200, catalogue.text
        assert [row["name"] for row in catalogue.json()["named_queries"]] == ["Regions"]


@pytest.mark.parametrize("alias", [None, "m"])
async def test_saved_list_display_relation_keeps_qualified_columns_inside_cte(alias):
    """Bug-11860: retargeting preserves implicit and explicit relation qualifiers."""
    from shared.saved_query import saved_query_over_model

    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", root_rows=[{"r": "ACME", "v": 100}])
        async with factory() as db:
            rule = await db.get(RowSecurityRule, ids.root_rule)
            rule.is_enabled = False
            await db.commit()
        qualifier = alias or '"Phase 3 orders"'
        relation = '"Phase 3 orders"' + (f' AS {alias}' if alias else '')
        saved = f'WITH q AS (SELECT {qualifier}."region" FROM {relation}) SELECT "region" FROM q'
        answer = await _execute(factory, ids, principal=None, request=routes.ExecuteRequest(
            model_id=str(ids.root_model), protocol="jdbc", force_route="source",
            raw_query=saved_query_over_model(saved, "phase3orders"),
        ))
        assert answer.columns == ["region"]
        assert answer.rows == [{"region": "ACME"}]


@pytest.mark.parametrize("qualified", [False, True])
@pytest.mark.parametrize("row_security", [False, True])
async def test_unshown_period_sort_keeps_repeated_labels_through_the_executor(qualified, row_security):
    """Bug-11263: preserve bound sort identity, positional values and RLS."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add")
        await _add_monthly_comparisons(
            factory, schema, ids, "packed",
            [(year, month) for year in (2025, 2026) for month in range(1, 13)],
        )
        async with factory() as db:
            if row_security:
                rule = await db.get(RowSecurityRule, ids.root_rule)
                rule.predicate_expression = "in('region', 'UK')"
                await db.execute(text(f'INSERT INTO "{schema}".phase3_orders_fact (region,value,d,y,q,p) '
                                      "VALUES ('private',999,DATE '2027-01-15',2027,20271,202701)"))
                await db.commit()
            where = " WHERE region = 'UK'" if row_security else ""
            expected = [dict(row) for row in (await db.execute(text(
                f'WITH totals AS (SELECT y,SUM(value) AS v FROM "{schema}".phase3_orders_fact{where} GROUP BY y) '
                'SELECT current.y AS x,42 AS x_1 FROM totals current LEFT JOIN totals prior '
                'ON prior.y=current.y-1 ORDER BY COALESCE(prior.v,0) DESC,current.y'
            ))).mappings()]
        qualifier = "m." if qualified else ""
        relation = "phase3orders AS m" if qualified else "phase3orders"
        response = await _execute(
            factory, ids, principal=_ADMIN_PRINCIPAL if row_security else None,
            request=routes.ExecuteRequest(
                model_id=str(ids.root_model), protocol="jdbc", force_route="source",
                raw_query=f'SELECT {qualifier}year AS x, 42 AS x FROM {relation} GROUP BY {qualifier}year '
                f'ORDER BY COALESCE({qualifier}prior, 0) DESC, {qualifier}year',
            ),
        )
        assert response.columns == ["x", "x_1"]
        assert response.rows == [{"x": 2026, "x_1": 42}, {"x": 2025, "x_1": 42}]
        assert response.rows == expected
        assert response.route_type == "source" and response.receipt_id
        if row_security:
            assert response.security_rules_applied == [str(ids.root_rule)]


async def test_technical_diagnostics_do_not_publish_a_row_excluded_by_security(monkeypatch):
    """Bug-11265: full public entry, valid technical lock, real RLS and PG data error."""
    from fastapi import Request
    from shared.auth.middleware import CurrentEmbedUser
    from shared.db.models import UserDefinedAttribute, UserDefinedAttributeColumnRef

    marker = "RLS_PRIVATE_TEST_MARKER"
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add")
        await _add_security_only_region_lookup(factory, schema, ids)
        column, uda, dimension, persona_id = [uuid.uuid4() for _ in range(4)]
        async with factory() as db:
            await db.execute(text(f'ALTER TABLE "{schema}".phase3_orders_fact ADD COLUMN raw_test_value text'))
            await db.execute(text(
                f'UPDATE "{schema}".phase3_orders_fact '
                'SET raw_test_value=CASE WHEN region=\'EMEA\' THEN \'1\' ELSE :marker END'
            ), {"marker": marker})
            db.add(ModelColumn(id=column, model_table_id=ids.root_table, column_name="raw_test_value", data_type="text"))
            db.add(UserDefinedAttribute(
                id=uda, model_id=ids.root_model, table_id=ids.root_table, name="numeric_code",
                expression="CAST(raw_test_value AS INTEGER)", output_data_type="integer", validated=True,
            ))
            await db.flush()
            db.add(UserDefinedAttributeColumnRef(attribute_id=uda, column_id=column))
            db.add(Dimension(id=dimension, model_id=ids.root_model, name="numeric_code", user_defined_attribute_id=uda))
            db.add(Persona(
                id=persona_id, model_id=ids.root_model, name="Technical", slug="technical",
                is_builtin_technical=True, includes_hidden_columns=True, bypass_row_security=False, audience_roles=[],
                included_measure_ids=[], included_dimension_ids=[], included_hierarchy_ids=[], default_filters={},
            ))
            await db.flush()
            version = await db.get(ModelVersion, ids.root_version)
            version.snapshot_json = await snapshot_model(ids.root_model, db)
            await db.commit()
        invalidate(ids.root_model)
        reset_request_pins()
        user = CurrentEmbedUser(
            "phase3-user", _TENANT, _USER, persona_id=str(persona_id),
            model_ids=[str(ids.root_model)], project_ids=[str(ids.project)],
            capabilities=["query"], rls_role="tenant_admin",
        )

        async def tenant_db(tenant_id):
            assert tenant_id == _TENANT
            async with factory() as db:
                try:
                    yield db
                finally:
                    await db.commit()

        monkeypatch.setattr('shared.db.session.get_tenant_db', tenant_db)

        async def query(raw):
            return await routes.execute_query(
                routes.ExecuteRequest(model_id=str(ids.root_model), protocol="jdbc", force_route="source", raw_query=raw),
                Request({"type": "http", "method": "POST", "path": "/api/v1/execute", "headers": []}),
                current_user=user, x_simulate_principal=None, x_simulate_roles=None,
                x_simulate_groups=None, x_simulate_claims=None,
            )

        allowed = await query("SELECT SUM(value) AS total FROM phase3orders")
        assert allowed.rows == [{"total": Decimal("12")}]
        assert allowed.security_rules_applied == [str(ids.root_rule)]
        with pytest.raises(HTTPException) as refused:
            await query("SELECT SUM(value) AS total FROM phase3orders WHERE numeric_code > 0")
        assert refused.value.status_code == 422
        assert "22P02" in str(refused.value.detail)
        assert marker not in str(refused.value.detail)


async def _seed(
    factory,
    schema: str,
    *,
    operator: str,
    combine_expression: dict | Callable[[SimpleNamespace], dict] | None = None,
    output_shape: str = "scalar",
    operand_count: int = 2,
    root_compatibility: str = "exact",
    other_compatibility: str = "exact",
    other_program_conformed: bool = True,
    root_rows: list[dict[str, object]] | None = None,
    other_rows: list[dict[str, object]] | None = None,
    third_rows: list[dict[str, object]] | None = None,
) -> SimpleNamespace:
    if output_shape not in {"scalar", "measure", "row_aligned"}:
        raise ValueError("test fixture output shape must be scalar, measure, or row_aligned")
    if operand_count not in {1, 2, 3}:
        raise ValueError("test fixture supports one to three operands")
    is_row_aligned = output_shape == "row_aligned"
    ids = SimpleNamespace(
        is_row_aligned=is_row_aligned,
        project=uuid.uuid4(), connection=uuid.uuid4(), root_model=uuid.uuid4(),
        other_model=uuid.uuid4(), root_source=uuid.uuid4(), other_source=uuid.uuid4(),
        root_table=uuid.uuid4(), other_table=uuid.uuid4(),
        root_region=uuid.uuid4(), root_value=uuid.uuid4(),
        other_region=uuid.uuid4(), other_value=uuid.uuid4(),
        root_dimension=uuid.uuid4(), other_dimension=uuid.uuid4(),
        conformed_region=uuid.uuid4(), root_conformed_binding=uuid.uuid4(),
        other_conformed_binding=uuid.uuid4(), third_conformed_binding=uuid.uuid4(),
        third_dimension=uuid.uuid4(),
        root_hierarchy=uuid.uuid4(), root_region_level=uuid.uuid4(),
        other_hierarchy=uuid.uuid4(), other_region_level=uuid.uuid4(),
        third_hierarchy=uuid.uuid4(), third_region_level=uuid.uuid4(),
        root_group=uuid.uuid4(), other_group=uuid.uuid4(),
        root_measure=uuid.uuid4(), other_measure=uuid.uuid4(),
        home_measure=uuid.uuid4(),
        root_binding=uuid.uuid4(), other_binding=uuid.uuid4(),
        root_rule=uuid.uuid4(), recipe=uuid.uuid4(),
        root_version=uuid.uuid4(), other_version=uuid.uuid4(),
        root_operand=uuid.uuid4(), other_operand=uuid.uuid4(),
        third_model=uuid.uuid4(), third_source=uuid.uuid4(), third_table=uuid.uuid4(),
        third_region=uuid.uuid4(), third_value=uuid.uuid4(), third_group=uuid.uuid4(),
        third_measure=uuid.uuid4(), third_binding=uuid.uuid4(), third_version=uuid.uuid4(),
        third_operand=uuid.uuid4(),
    )
    root_relation = f"{schema}.phase3_orders_fact"
    other_relation = f"{schema}.phase3_payments_fact"
    third_relation = f"{schema}.phase3_adjustments_fact"
    if root_rows is None:
        root_rows = (
            [
                {"r": 101, "v": Decimal("8.00")},
                {"r": 101, "v": Decimal("4.00")},
                {"r": 202, "v": Decimal("100.00")},
            ]
            if is_row_aligned
            else [
                {"r": "EMEA", "v": Decimal("8.00")},
                {"r": "EMEA", "v": Decimal("4.00")},
                {"r": "APAC", "v": Decimal("100.00")},
            ]
        )
    if other_rows is None:
        other_rows = (
            [
                {"r": 101, "v": Decimal("3.00")},
                {"r": 202, "v": Decimal("7.00")},
                {"r": 303, "v": Decimal("9.00")},
            ]
            if is_row_aligned
            else [
                {"r": "EMEA", "v": Decimal("3.00")},
                {"r": "APAC", "v": Decimal("7.00")},
            ]
        )
    if third_rows is None:
        third_rows = (
            [{"r": 101, "v": Decimal("5.00")}]
            if is_row_aligned
            else [{"r": "EMEA", "v": Decimal("5.00")}]
        )
    root_key_column_name = "sales_region_key" if is_row_aligned else "region"
    other_key_column_name = "budget_region_code" if is_row_aligned else "region"
    third_key_column_name = "adjustment_region_id" if is_row_aligned else "region"
    root_dimension_name = root_key_column_name
    other_dimension_name = other_key_column_name
    third_dimension_name = third_key_column_name
    key_data_type = "integer" if is_row_aligned else "text"
    operand_specs = [
        (ids.root_operand, ids.root_model, ids.root_group, ids.root_measure),
    ]
    if operand_count >= 2:
        operand_specs.append((ids.other_operand, ids.other_model, ids.other_group, ids.other_measure))
    if operand_count >= 3:
        operand_specs.append((ids.third_operand, ids.third_model, ids.third_group, ids.third_measure))
    combine_refs = [
        {"ref": {"operand_id": str(operand_id), "measure_id": str(measure_id)}}
        for operand_id, _model_id, _group_id, measure_id in operand_specs
    ]
    # C3: binding rows no longer store exact/rollup labels. Program grain_rank
    # remains 0 here; hierarchy/matcher-owned roll-up proof is separate work.
    _ = (root_compatibility, other_compatibility)
    operand_bindings = {
        str(ids.root_operand): [{
            "conformed_dimension_id": str(ids.conformed_region),
            "binding_id": str(ids.root_conformed_binding),
            "grain_rank": 0,
        }],
        str(ids.other_operand): [{
            "conformed_dimension_id": str(ids.conformed_region),
            "binding_id": str(ids.other_conformed_binding),
            "grain_rank": 0,
        }],
        str(ids.third_operand): [{
            "conformed_dimension_id": str(ids.conformed_region),
            "binding_id": str(ids.third_conformed_binding),
            "grain_rank": 0,
        }],
    }
    if callable(combine_expression):
        combine_expression = combine_expression(ids)
    program_kind = "table_program" if is_row_aligned else "composite_measure"
    program = {
        "kind": program_kind,
        "operands": [
            {
                "id": str(operand_id),
                "name": "orders" if index == 0 else "payments" if index == 1 else "adjustments",
                "model_id": str(model_id),
                "fact_group_id": str(group_id),
                "measure_ids": [str(measure_id)],
                "dimension_bindings": (
                    operand_bindings[str(operand_id)]
                    if is_row_aligned
                    and (operand_id != ids.other_operand or other_program_conformed)
                    else []
                ),
            }
            for index, (operand_id, model_id, group_id, measure_id) in enumerate(operand_specs)
        ],
        "combine": (
            combine_expression
            if combine_expression is not None
            else (
                combine_refs[0]
                if operand_count == 1
                else {"op": operator, "args": combine_refs}
            )
        ),
        "output": {
            "shape": output_shape,
            "columns": [{
                "name": "combined_value",
                "data_type": "numeric",
                "source": None if is_row_aligned else combine_refs[0]["ref"],
            }],
            "alignment": ([{
                "conformed_dimension_id": str(ids.conformed_region),
                "grain_rank": 0,
            }] if is_row_aligned else []),
        },
    }
    async with factory() as db:
        await db.execute(
            text(
                f'CREATE TABLE "{schema}"."phase3_orders_fact" '
                f"({root_key_column_name} {key_data_type} NOT NULL, value numeric)"
            )
        )
        await db.execute(
            text(
                f'CREATE TABLE "{schema}"."phase3_payments_fact" '
                f"({other_key_column_name} {key_data_type} NOT NULL, value numeric)"
            )
        )
        if operand_count >= 3:
            await db.execute(
                text(
                    f'CREATE TABLE "{schema}"."phase3_adjustments_fact" '
                    f"({third_key_column_name} {key_data_type} NOT NULL, value numeric)"
                )
            )
        await db.execute(
            text(
                f'INSERT INTO "{schema}"."phase3_orders_fact" '
                f'("{root_key_column_name}", value) VALUES (:r, :v)'
            ),
            root_rows,
        )
        await db.execute(
            text(
                f'INSERT INTO "{schema}"."phase3_payments_fact" '
                f'("{other_key_column_name}", value) VALUES (:r, :v)'
            ),
            other_rows,
        )
        if operand_count >= 3:
            await db.execute(
                text(
                    f'INSERT INTO "{schema}"."phase3_adjustments_fact" '
                    f'("{third_key_column_name}", value) VALUES (:r, :v)'
                ),
                third_rows,
            )
        db.add(
            Project(id=ids.project, slug="phase3-composite", display_name="Phase 3")
        )
        db.add(
            ProjectConnection(
                id=ids.connection,
                project_id=ids.project,
                display_name="same-db",
                connection_type="postgresql",
                encrypted_credentials=_source_credentials(),
                config={"schema": schema},
            )
        )
        db.add_all(
            [
                Model(
                    id=ids.root_model,
                    project_id=ids.project,
                    slug="phase3orders",
                    display_name="Phase 3 orders",
                    seed="phase3-orders",
                ),
                Model(
                    id=ids.other_model,
                    project_id=ids.project,
                    slug="phase3payments",
                    display_name="Phase 3 payments",
                    seed="phase3-payments",
                ),
                *([
                    Model(
                        id=ids.third_model,
                        project_id=ids.project,
                        slug="phase3adjustments",
                        display_name="Phase 3 adjustments",
                        seed="phase3-adjustments",
                    )
                ] if operand_count >= 3 else []),
            ]
        )
        db.add_all(
            [
                DataSource(
                    id=ids.root_source,
                    model_id=ids.root_model,
                    project_connection_id=ids.connection,
                    source_type="postgresql",
                    display_name="orders source",
                    default_schema=schema,
                    config={},
                ),
                DataSource(
                    id=ids.other_source,
                    model_id=ids.other_model,
                    project_connection_id=ids.connection,
                    source_type="postgresql",
                    display_name="payments source",
                    default_schema=schema,
                    config={},
                ),
                *([
                    DataSource(
                        id=ids.third_source,
                        model_id=ids.third_model,
                        project_connection_id=ids.connection,
                        source_type="postgresql",
                        display_name="adjustments source",
                        default_schema=schema,
                        config={},
                    )
                ] if operand_count >= 3 else []),
            ]
        )
        await db.flush()
        db.add_all(
            [
                ModelTable(
                    id=ids.root_table,
                    model_id=ids.root_model,
                    source_id=ids.root_source,
                    table_type="fact",
                    physical_name=root_relation,
                    alias="phase3_orders_fact",
                    display_name="Orders",
                ),
                ModelTable(
                    id=ids.other_table,
                    model_id=ids.other_model,
                    source_id=ids.other_source,
                    table_type="fact",
                    physical_name=other_relation,
                    alias="phase3_payments_fact",
                    display_name="Payments",
                ),
                *([
                    ModelTable(
                        id=ids.third_table,
                        model_id=ids.third_model,
                        source_id=ids.third_source,
                        table_type="fact",
                        physical_name=third_relation,
                        alias="phase3_adjustments_fact",
                        display_name="Adjustments",
                    )
                ] if operand_count >= 3 else []),
            ]
        )
        await db.flush()
        db.add_all(
            [
                ModelColumn(
                    id=ids.root_region,
                    model_table_id=ids.root_table,
                    column_name=root_key_column_name,
                    data_type=key_data_type,
                    is_nullable=False,
                ),
                ModelColumn(
                    id=ids.root_value,
                    model_table_id=ids.root_table,
                    column_name="value",
                    data_type="numeric",
                    is_nullable=True,
                ),
                ModelColumn(
                    id=ids.other_region,
                    model_table_id=ids.other_table,
                    column_name=other_key_column_name,
                    data_type=key_data_type,
                    is_nullable=False,
                ),
                ModelColumn(
                    id=ids.other_value,
                    model_table_id=ids.other_table,
                    column_name="value",
                    data_type="numeric",
                    is_nullable=True,
                ),
                *([
                    ModelColumn(
                        id=ids.third_region,
                        model_table_id=ids.third_table,
                        column_name=third_key_column_name,
                        data_type=key_data_type,
                        is_nullable=False,
                    ),
                    ModelColumn(
                        id=ids.third_value,
                        model_table_id=ids.third_table,
                        column_name="value",
                        data_type="numeric",
                        is_nullable=True,
                    ),
                ] if operand_count >= 3 else []),
            ]
        )
        await db.flush()
        db.add_all(
            [
                FactGroup(
                    id=ids.root_group,
                    model_id=ids.root_model,
                    name="Orders",
                    slug="orders",
                ),
                FactGroup(
                    id=ids.other_group,
                    model_id=ids.other_model,
                    name="Payments",
                    slug="payments",
                ),
                FactGroupTableBinding(
                    id=ids.root_binding,
                    fact_group_id=ids.root_group,
                    model_table_id=ids.root_table,
                ),
                FactGroupTableBinding(
                    id=ids.other_binding,
                    fact_group_id=ids.other_group,
                    model_table_id=ids.other_table,
                ),
                *([
                    FactGroup(
                        id=ids.third_group,
                        model_id=ids.third_model,
                        name="Adjustments",
                        slug="adjustments",
                    ),
                    FactGroupTableBinding(
                        id=ids.third_binding,
                        fact_group_id=ids.third_group,
                        model_table_id=ids.third_table,
                    ),
                ] if operand_count >= 3 else []),
                Dimension(
                    id=ids.root_dimension,
                    model_id=ids.root_model,
                    name=root_dimension_name,
                    source_column_id=ids.root_region,
                ),
                Dimension(
                    id=ids.other_dimension,
                    model_id=ids.other_model,
                    name=other_dimension_name,
                    source_column_id=ids.other_region,
                ),
                *([
                    Dimension(
                        id=ids.third_dimension,
                        model_id=ids.third_model,
                        name=third_dimension_name,
                        source_column_id=ids.third_region,
                    )
                ] if operand_count >= 3 else []),
                Measure(
                    id=ids.root_measure,
                    model_id=ids.root_model,
                    name="value",
                    source_column_id=ids.root_value,
                    measure_type="standard",
                    data_type="numeric",
                    default_agg="sum",
                ),
                Measure(
                    id=ids.other_measure,
                    model_id=ids.other_model,
                    name="value",
                    source_column_id=ids.other_value,
                    measure_type="standard",
                    data_type="numeric",
                    default_agg="sum",
                ),
                *([
                    Measure(
                        id=ids.third_measure,
                        model_id=ids.third_model,
                        name="value",
                        source_column_id=ids.third_value,
                        measure_type="standard",
                        data_type="numeric",
                        default_agg="sum",
                    )
                ] if operand_count >= 3 else []),
                RowSecurityRule(
                    id=ids.root_rule,
                    model_id=ids.root_model,
                    name="Phase 3 EMEA",
                    dimension_path=root_dimension_name,
                    rule_type="role_predicate",
                    predicate_expression=f"in('{root_dimension_name}', 'EMEA')",
                    applies_to_roles=["tenant_admin"],
                    is_enabled=not is_row_aligned,
                ),
                ProjectCrossModelRecipe(
                    id=ids.recipe,
                    project_id=ids.project,
                    name="Orders plus payments",
                    parameters=[],
                    steps=[],
                    semantic_program=program,
                ),
                *([Measure(
                    id=ids.home_measure,
                    model_id=ids.root_model,
                    name="combined_value",
                    measure_type="composite",
                    data_type="numeric",
                    default_agg="sum",
                    semantic_program_id=ids.recipe,
                )] if not is_row_aligned else []),
            ]
        )
        await db.flush()
        if is_row_aligned:
            db.add_all(
                [
                    HierarchyDefinition(
                        id=ids.root_hierarchy,
                        model_id=ids.root_model,
                        name="Orders region hierarchy",
                        type="explicit",
                        dimension_kind="entity",
                    ),
                    HierarchyDefinition(
                        id=ids.other_hierarchy,
                        model_id=ids.other_model,
                        name="Payments region hierarchy",
                        type="explicit",
                        dimension_kind="entity",
                    ),
                    *([
                        HierarchyDefinition(
                            id=ids.third_hierarchy,
                            model_id=ids.third_model,
                            name="Adjustments region hierarchy",
                            type="explicit",
                            dimension_kind="entity",
                        )
                    ] if operand_count >= 3 else []),
                ]
            )
            await db.flush()
            db.add_all(
                [
                    HierarchyLevel(
                        id=ids.root_region_level,
                        hierarchy_id=ids.root_hierarchy,
                        name=root_dimension_name,
                        ordinal=0,
                        key_attribute_id=ids.root_region,
                        key_attribute_source="physical_column",
                    ),
                    HierarchyLevel(
                        id=ids.other_region_level,
                        hierarchy_id=ids.other_hierarchy,
                        name=other_dimension_name,
                        ordinal=0,
                        key_attribute_id=ids.other_region,
                        key_attribute_source="physical_column",
                    ),
                    *([
                        HierarchyLevel(
                            id=ids.third_region_level,
                            hierarchy_id=ids.third_hierarchy,
                            name=third_dimension_name,
                            ordinal=0,
                            key_attribute_id=ids.third_region,
                            key_attribute_source="physical_column",
                        )
                    ] if operand_count >= 3 else []),
                ]
            )
        if is_row_aligned:
            db.add(
                ConformedDimension(
                    id=ids.conformed_region,
                    project_id=ids.project,
                    name="shared_region",
                    display_name="Shared region",
                )
            )
            db.add_all(
                [
                    FactGroupDimensionBinding(
                        id=ids.root_conformed_binding,
                        model_id=ids.root_model,
                        fact_group_id=ids.root_group,
                        dimension_id=ids.root_dimension,
                        conformed_dimension_id=ids.conformed_region,
                    ),
                    FactGroupDimensionBinding(
                        id=ids.other_conformed_binding,
                        model_id=ids.other_model,
                        fact_group_id=ids.other_group,
                        dimension_id=ids.other_dimension,
                        conformed_dimension_id=ids.conformed_region,
                    ),
                    *([
                        FactGroupDimensionBinding(
                            id=ids.third_conformed_binding,
                            model_id=ids.third_model,
                            fact_group_id=ids.third_group,
                            dimension_id=ids.third_dimension,
                            conformed_dimension_id=ids.conformed_region,
                        )
                    ] if operand_count >= 3 else []),
                ]
            )
        await db.commit()

    async with factory() as db:
        root_snapshot = await snapshot_model(ids.root_model, db)
        other_snapshot = await snapshot_model(ids.other_model, db)
        third_snapshot = (
            await snapshot_model(ids.third_model, db) if operand_count >= 3 else None
        )
        db.add_all(
            [
                ModelVersion(
                    id=ids.root_version,
                    model_id=ids.root_model,
                    version_number=1,
                    snapshot_json=root_snapshot,
                    summary="phase3 scalar proof",
                    created_by="phase3-test",
                ),
                ModelVersion(
                    id=ids.other_version,
                    model_id=ids.other_model,
                    version_number=1,
                    snapshot_json=other_snapshot,
                    summary="phase3 scalar proof",
                    created_by="phase3-test",
                ),
                *([
                    ModelVersion(
                        id=ids.third_version,
                        model_id=ids.third_model,
                        version_number=1,
                        snapshot_json=third_snapshot,
                        summary="phase3 measure proof",
                        created_by="phase3-test",
                    )
                ] if operand_count >= 3 else []),
            ]
        )
        await db.flush()
        root_model = await db.get(Model, ids.root_model)
        other_model = await db.get(Model, ids.other_model)
        root_model.deployed_version_id = ids.root_version
        root_model.deploy_epoch = 1
        other_model.deployed_version_id = ids.other_version
        other_model.deploy_epoch = 1
        if operand_count >= 3:
            third_model = await db.get(Model, ids.third_model)
            third_model.deployed_version_id = ids.third_version
            third_model.deploy_epoch = 1
        await db.commit()
    return ids


async def _install_root_test_pocket(factory, schema: str, model_ids, query_fingerprint: str):
    """Materialise the root fact rows with the normal pocket row manifest."""
    target_id, pocket_id, run_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    table_name = f"phase3_pocket_{uuid.uuid4().hex[:12]}"
    now = datetime.now(UTC)
    async with factory() as db:
        model = await db.get(Model, model_ids.root_model)
        db.add(DataTarget(
            id=target_id, model_id=model_ids.root_model,
            project_connection_id=model_ids.connection,
            target_type="postgresql", display_name="Group 6 test target",
            config={"schema": schema},
        ))
        await db.flush()
        model.target_id = target_id
        await db.flush()
        pocket = PocketDefinition(
            id=pocket_id, model_id=model_ids.root_model, target_id=target_id,
            physical_table_name=table_name, target_schema=schema,
            defining_sql="SELECT * FROM phase3orders WHERE region = 'EMEA'",
            query_fingerprint=query_fingerprint,
            predicate_set_hash="group6-value-positive", status="fresh",
            population_eligibility="unknown", row_count=3, storage_bytes=300,
            last_refresh_at=now,
            built_for_version_id=model_ids.root_version, built_for_epoch=1,
        )
        db.add(pocket)
        await db.flush()
        db.add_all([
            PocketPredicate(
                pocket_definition_id=pocket_id, column_name="region",
                operator="eq", value_json={"value": "EMEA"},
            ),
            PocketRefreshRun(
                id=run_id, pocket_definition_id=pocket_id,
                refresh_mode="full", status="completed",
                triggered_by="group6-test", completed_at=now, rows_written=3,
            ),
        ])
        await db.execute(text(
            f'CREATE TABLE "{schema}"."{table_name}" (region text, value numeric)'
        ))
        await db.execute(text(
            f'INSERT INTO "{schema}"."{table_name}" (region, value) '
            f'SELECT region, value FROM "{schema}"."phase3_orders_fact"'
        ))
        await db.commit()

        from shared.artifact_target_binding import resolve_source_binding_dict
        from shared.pocket.row_manifest import write_pocket_row_manifest

        connection = await db.get(ProjectConnection, model_ids.connection)
        target = await db.get(DataTarget, target_id)
        pocket = await db.get(PocketDefinition, pocket_id)
        source_binding = await resolve_source_binding_dict(
            model_ids.root_model, connection, tenant_session=db, system_session=db,
        )
        assert await write_pocket_row_manifest(
            pocket=pocket, run_id=run_id, target=target, target_conn=connection,
            target_schema=schema, target_table=table_name,
            deployed_version_id=model_ids.root_version,
            tenant_session=db, system_session=db,
            source_binding_dict=source_binding,
        )
        await db.commit()
    return pocket_id


async def _publish_root_table_alias(
    factory, ids: SimpleNamespace, *, canonical_group: uuid.UUID | None = None,
    explicit_measure_lineage: bool = True,
) -> SimpleNamespace:
    """Publish one selected root occurrence while retaining canonical IDs."""
    alias_ids = SimpleNamespace(
        table=uuid.uuid4(),
        region=uuid.uuid4(),
        value=uuid.uuid4(),
        canonical_group=canonical_group or uuid.uuid4(),
    )
    async with factory() as db:
        canonical = await db.get(ModelTable, ids.root_table)
        assert canonical is not None
        alias_table = ModelTable(
            id=alias_ids.table,
            model_id=canonical.model_id,
            source_id=canonical.source_id,
            alias_of_table_id=canonical.id,
            table_type=canonical.table_type,
            physical_name=canonical.physical_name,
            alias="phase3_orders_shipments",
            display_name="Orders shipments",
        )
        db.add(alias_table)
        await db.flush()
        db.add_all(
            [
                ModelColumn(
                    id=alias_ids.region,
                    model_table_id=alias_ids.table,
                    alias_of_column_id=ids.root_region,
                    column_name="region",
                    data_type="text",
                    is_nullable=False,
                ),
                ModelColumn(
                    id=alias_ids.value,
                    model_table_id=alias_ids.table,
                    alias_of_column_id=ids.root_value,
                    column_name="value",
                    data_type="numeric",
                    is_nullable=True,
                ),
            ]
        )
        binding = await db.get(FactGroupTableBinding, ids.root_binding)
        assert binding is not None
        binding.model_table_id = alias_ids.table
        # The canonical fact retains its one owner; the original group now
        # participates through an explicit alias, as publication requires.
        db.add(FactGroup(
            id=alias_ids.canonical_group, model_id=ids.root_model,
            name="Canonical orders", slug="canonical-orders",
        ))
        await db.flush()
        db.add(FactGroupTableBinding(
            id=uuid.uuid4(), fact_group_id=alias_ids.canonical_group,
            model_table_id=ids.root_table,
        ))
        await db.flush()

        version = await db.get(ModelVersion, ids.root_version)
        assert version is not None
        snapshot = await snapshot_model(ids.root_model, db)
        if not explicit_measure_lineage:
            # Exercise the router's refusal of a stored snapshot whose alias
            # lacks lineage. The current authoring path refuses to save it.
            value_column = next(row for row in snapshot["columns"] if row["id"] == str(alias_ids.value))
            value_column["alias_of_column_id"] = None
        version.snapshot_json = snapshot
        model = await db.get(Model, ids.root_model)
        assert model is not None
        model.deploy_epoch += 1
        await db.commit()
    return alias_ids



async def _publish_inequivalent_root_alias_groups(
    factory,
    schema: str,
    ids: SimpleNamespace,
    *,
    canonical_group: uuid.UUID | None = None,
    difference: str = "mandatory_population",
) -> SimpleNamespace:
    """Two field-covering groups whose populations are not proven equivalent.

    Starts from the equivalent alias publish, then adds a shared status
    dimension and makes only the alias path population-defining (or changes
    join orientation). Ordinary selection must refuse rather than pick by id.
    """
    alias_ids = await _publish_root_table_alias(
        factory, ids, canonical_group=canonical_group,
    )
    status_table = uuid.uuid4()
    status_key = uuid.uuid4()
    status_code = uuid.uuid4()
    canonical_join = uuid.uuid4()
    alias_join = uuid.uuid4()
    async with factory() as db:
        await db.execute(
            text(
                f'CREATE TABLE "{schema}".phase3_order_status '
                f'(region text PRIMARY KEY, status_code text NOT NULL)'
            )
        )
        await db.execute(
            text(
                f'INSERT INTO "{schema}".phase3_order_status '
                "(region, status_code) VALUES ('EMEA', 'shipped'), ('APAC', 'open')"
            )
        )
        db.add(
            ModelTable(
                id=status_table,
                model_id=ids.root_model,
                source_id=ids.root_source,
                table_type="dim_detail",
                physical_name=f"{schema}.phase3_order_status",
                alias="phase3_order_status",
                display_name="Order status",
            )
        )
        await db.flush()
        db.add_all(
            [
                ModelColumn(
                    id=status_key,
                    model_table_id=status_table,
                    column_name="region",
                    data_type="text",
                    is_nullable=False,
                ),
                ModelColumn(
                    id=status_code,
                    model_table_id=status_table,
                    column_name="status_code",
                    data_type="text",
                    is_nullable=False,
                ),
            ]
        )
        await db.flush()
        # Both owner groups retain the status table; only the alias join is
        # population-defining / differently oriented so answers diverge.
        db.add_all(
            [
                FactGroupTableBinding(
                    id=uuid.uuid4(),
                    fact_group_id=ids.root_group,
                    model_table_id=status_table,
                ),
                FactGroupTableBinding(
                    id=uuid.uuid4(),
                    fact_group_id=alias_ids.canonical_group,
                    model_table_id=status_table,
                ),
                Join(
                    id=canonical_join,
                    model_id=ids.root_model,
                    left_table_id=ids.root_table,
                    left_column_id=ids.root_region,
                    right_table_id=status_table,
                    right_column_id=status_key,
                    join_type="left",
                    cardinality="many_to_one",
                    population_participation=(
                        "population_defining"
                        if difference == "orientation"
                        else "enrichment_only"
                    ),
                ),
                Join(
                    id=alias_join,
                    model_id=ids.root_model,
                    left_table_id=alias_ids.table,
                    left_column_id=alias_ids.region,
                    right_table_id=status_table,
                    right_column_id=status_key,
                    join_type="inner" if difference == "orientation" else "left",
                    cardinality="many_to_one",
                    population_participation="population_defining",
                ),
            ]
        )
        await db.flush()
        version = await db.get(ModelVersion, ids.root_version)
        assert version is not None
        version.snapshot_json = await snapshot_model(ids.root_model, db)
        model = await db.get(Model, ids.root_model)
        assert model is not None
        model.deploy_epoch += 1
        await db.commit()
    alias_ids.status_table = status_table
    alias_ids.difference = difference
    return alias_ids


async def _seed_same_model_sales_budget(
    factory,
    schema: str,
    *,
    enable_rls: bool = False,
) -> SimpleNamespace:
    """Build the exact-grain two-fact fixture used by the P3-C6 proof."""
    ids = await _seed(
        factory,
        schema,
        operator="sub",
        output_shape="row_aligned",
        root_rows=[
            {"r": 101, "v": Decimal("8.00")},
            {"r": 101, "v": Decimal("4.00")},
            {"r": 202, "v": Decimal("100.00")},
        ],
        other_rows=[
            {"r": 101, "v": Decimal("3.00")},
            {"r": 202, "v": Decimal("7.00")},
        ],
    )
    ids.conformed_period = uuid.uuid4()
    ids.root_period = uuid.uuid4()
    ids.other_period = uuid.uuid4()
    ids.root_period_dimension = uuid.uuid4()
    ids.other_period_dimension = uuid.uuid4()
    ids.root_period_binding = uuid.uuid4()
    ids.other_period_binding = uuid.uuid4()
    ids.root_period_column = "sales_period_key"
    ids.other_period_column = "budget_period_key"

    async with factory() as db:
        await db.execute(
            text(
                f'ALTER TABLE "{schema}"."phase3_orders_fact" '
                f'ADD COLUMN "{ids.root_period_column}" integer'
            )
        )
        await db.execute(
            text(
                f'ALTER TABLE "{schema}"."phase3_payments_fact" '
                f'ADD COLUMN "{ids.other_period_column}" integer'
            )
        )
        await db.execute(
            text(
                f'INSERT INTO "{schema}"."phase3_payments_fact" '
                f'("budget_region_code", "{ids.other_period_column}", value) '
                "VALUES (101, 2024, 2.00)"
            )
        )
        await db.execute(
            text(
                f'UPDATE "{schema}"."phase3_orders_fact" '
                f'SET "{ids.root_period_column}" = CASE '
                'WHEN "sales_region_key" = 101 THEN 2024 ELSE 2025 END'
            )
        )
        await db.execute(
            text(
                f'UPDATE "{schema}"."phase3_payments_fact" '
                f'SET "{ids.other_period_column}" = CASE '
                'WHEN "budget_region_code" = 101 THEN 2024 ELSE 2025 END'
            )
        )

        other_model = await db.get(Model, ids.other_model)
        other_source = await db.get(DataSource, ids.other_source)
        other_table = await db.get(ModelTable, ids.other_table)
        other_group = await db.get(FactGroup, ids.other_group)
        other_dimension = await db.get(Dimension, ids.other_dimension)
        other_hierarchy = await db.get(HierarchyDefinition, ids.other_hierarchy)
        root_measure = await db.get(Measure, ids.root_measure)
        other_measure = await db.get(Measure, ids.other_measure)
        other_binding = await db.get(FactGroupDimensionBinding, ids.other_conformed_binding)
        assert other_model is not None
        assert other_source is not None
        assert other_table is not None
        assert other_group is not None
        assert other_dimension is not None
        assert other_hierarchy is not None
        assert root_measure is not None
        assert other_measure is not None
        assert other_binding is not None
        # The initial helper uses the same measure name in two separate models.
        # Rename both while they are still in their original models, before
        # moving the budget rows into the sales model; otherwise the existing
        # (model_id, name) uniqueness check flushes the move with two `value`
        # measures and aborts the fixture before the query path runs.
        root_measure.name = "actual_sales"
        other_measure.name = "budget"
        # Keep the two physical tables and fact groups distinct, but place both
        # governed populations in one deployed model.
        other_source.model_id = ids.root_model
        other_table.model_id = ids.root_model
        other_group.model_id = ids.root_model
        other_dimension.model_id = ids.root_model
        other_hierarchy.model_id = ids.root_model
        other_measure.model_id = ids.root_model
        other_binding.model_id = ids.root_model

        root_dimension = await db.get(Dimension, ids.root_dimension)
        root_rule = await db.get(RowSecurityRule, ids.root_rule)
        conformed_region = await db.get(ConformedDimension, ids.conformed_region)
        assert root_dimension is not None
        assert root_rule is not None
        assert conformed_region is not None
        conformed_region.name = "shared_region"
        root_rule.is_enabled = enable_rls
        root_rule.predicate_expression = "in('sales_region_key', '101')"

        db.add_all(
            [
                ModelColumn(
                    id=ids.root_period,
                    model_table_id=ids.root_table,
                    column_name=ids.root_period_column,
                    data_type="integer",
                    is_nullable=False,
                ),
                ModelColumn(
                    id=ids.other_period,
                    model_table_id=ids.other_table,
                    column_name=ids.other_period_column,
                    data_type="integer",
                    is_nullable=False,
                ),
            ]
        )
        # Persist the source columns before the dimensions and conformed
        # bindings that reference them.  The fixture supplies explicit IDs but
        # no ORM relationship objects, so relying on one unit-of-work flush can
        # make PostgreSQL insert the dependent dimensions first and violate the
        # model_columns foreign key.
        await db.flush()
        root_period_hierarchy = uuid.uuid4()
        other_period_hierarchy = uuid.uuid4()
        root_period_level = uuid.uuid4()
        other_period_level = uuid.uuid4()
        db.add_all(
            [
                HierarchyDefinition(
                    id=root_period_hierarchy,
                    model_id=ids.root_model,
                    name="Sales period hierarchy",
                    type="explicit",
                    dimension_kind="time",
                ),
                HierarchyDefinition(
                    id=other_period_hierarchy,
                    model_id=ids.root_model,
                    name="Budget period hierarchy",
                    type="explicit",
                    dimension_kind="time",
                ),
            ]
        )
        await db.flush()
        db.add_all(
            [
                HierarchyLevel(
                    id=root_period_level,
                    hierarchy_id=root_period_hierarchy,
                    name=ids.root_period_column,
                    ordinal=0,
                    key_attribute_id=ids.root_period,
                    key_attribute_source="physical_column",
                ),
                HierarchyLevel(
                    id=other_period_level,
                    hierarchy_id=other_period_hierarchy,
                    name=ids.other_period_column,
                    ordinal=0,
                    key_attribute_id=ids.other_period,
                    key_attribute_source="physical_column",
                ),
            ]
        )
        db.add_all(
            [
                Dimension(
                    id=ids.root_period_dimension,
                    model_id=ids.root_model,
                    name=ids.root_period_column,
                    source_column_id=ids.root_period,
                ),
                Dimension(
                    id=ids.other_period_dimension,
                    model_id=ids.root_model,
                    name=ids.other_period_column,
                    source_column_id=ids.other_period,
                ),
                ConformedDimension(
                    id=ids.conformed_period,
                    project_id=ids.project,
                    name="shared_period",
                    display_name="Shared period",
                ),
                FactGroupDimensionBinding(
                    id=ids.root_period_binding,
                    model_id=ids.root_model,
                    fact_group_id=ids.root_group,
                    dimension_id=ids.root_period_dimension,
                    conformed_dimension_id=ids.conformed_period,
                ),
                FactGroupDimensionBinding(
                    id=ids.other_period_binding,
                    model_id=ids.root_model,
                    fact_group_id=ids.other_group,
                    dimension_id=ids.other_period_dimension,
                    conformed_dimension_id=ids.conformed_period,
                ),
            ]
        )
        recipe = await db.get(ProjectCrossModelRecipe, ids.recipe)
        root_version = await db.get(ModelVersion, ids.root_version)
        assert recipe is not None
        assert root_version is not None
        sales_ref = {
            "ref": {
                "operand_id": str(ids.root_operand),
                "measure_id": str(ids.root_measure),
            }
        }
        budget_ref = {
            "ref": {
                "operand_id": str(ids.other_operand),
                "measure_id": str(ids.other_measure),
            }
        }
        recipe.semantic_program = {
            "kind": "table_program",
            "operands": [
                {
                    "id": str(ids.root_operand),
                    "name": "sales",
                    "model_id": str(ids.root_model),
                    "fact_group_id": str(ids.root_group),
                    "measure_ids": [str(ids.root_measure)],
                    "dimension_bindings": [
                        {
                            "conformed_dimension_id": str(ids.conformed_period),
                            "binding_id": str(ids.root_period_binding),
                            "grain_rank": 0,
                        },
                        {
                            "conformed_dimension_id": str(ids.conformed_region),
                            "binding_id": str(ids.root_conformed_binding),
                            "grain_rank": 0,
                        },
                    ],
                },
                {
                    "id": str(ids.other_operand),
                    "name": "budget",
                    "model_id": str(ids.root_model),
                    "fact_group_id": str(ids.other_group),
                    "measure_ids": [str(ids.other_measure)],
                    "dimension_bindings": [
                        {
                            "conformed_dimension_id": str(ids.conformed_period),
                            "binding_id": str(ids.other_period_binding),
                            "grain_rank": 0,
                        },
                        {
                            "conformed_dimension_id": str(ids.conformed_region),
                            "binding_id": str(ids.other_conformed_binding),
                            "grain_rank": 0,
                        },
                    ],
                },
            ],
            "combine": {"op": "sub", "args": [sales_ref, budget_ref]},
            "output": {
                "shape": "row_aligned",
                "columns": [
                    {"name": "actual_sales", "data_type": "numeric", "source": sales_ref["ref"]},
                    {"name": "budget", "data_type": "numeric", "source": budget_ref["ref"]},
                    {"name": "variance", "data_type": "numeric", "source": None},
                ],
                "alignment": [
                    {"conformed_dimension_id": str(ids.conformed_period), "grain_rank": 0},
                    {"conformed_dimension_id": str(ids.conformed_region), "grain_rank": 0},
                ],
            },
        }
        await db.flush()
        root_snapshot = await snapshot_model(ids.root_model, db)
        root_version.snapshot_json = root_snapshot
        await db.commit()
    return ids


async def _seed_sales_aggregate(
    factory,
    schema: str,
    ids: SimpleNamespace,
    *,
    grain: tuple[str, ...] = ("sales_period_key", "sales_region_key"),
    measure_name: str = "actual_sales",
    statistics: tuple[str, ...] = ("sum",),
) -> uuid.UUID:
    """Materialise one ordinary managed Sales aggregate in the fixture database."""
    aggregate_id = uuid.uuid4()
    target_id = uuid.uuid4()
    physical_table = f"phase3_sales_aggregate_{uuid.uuid4().hex}"
    selected_columns = [
        ids.root_period_column if name == "sales_period_key" else name
        for name in grain
    ]
    group_sql = ", ".join(f'"{name}"' for name in selected_columns)
    statistic_sql = {
        "sum": "SUM(value)",
        "min": "MIN(value)",
        "max": "MAX(value)",
        "count": "COUNT(value)",
        "count_distinct": "COUNT(DISTINCT value)",
    }
    select_stats = [
        f'{statistic_sql[stat]} AS "{measure_name}__{stat}"'
        for stat in statistics
    ]
    if "count" in statistics:
        select_stats.append('COUNT(*) AS "__row_count__count"')

    async with factory() as db:
        await db.execute(
            text(
                f'CREATE TABLE "{schema}"."{physical_table}" AS '
                f'SELECT {group_sql}, {", ".join(select_stats)} '
                f'FROM "{schema}"."phase3_orders_fact" '
                f"GROUP BY {group_sql}"
            )
        )
        db.add(
            DataTarget(
                id=target_id,
                model_id=ids.root_model,
                project_connection_id=ids.connection,
                target_type="postgresql",
                display_name="Phase 3 Sales aggregate target",
                config={"schema": schema},
            )
        )
        await db.flush()
        db.add(
            AggregateDefinition(
                id=aggregate_id,
                model_id=ids.root_model,
                target_id=target_id,
                physical_table_name=physical_table,
                target_schema=schema,
                status="fresh",
                grain=list(grain),
                grain_physical_cols=selected_columns,
                built_for_version_id=ids.root_version,
                built_for_epoch=1,
                last_refreshed_at=datetime.now(timezone.utc),
                is_stale=False,
                creation_reason="manual",
            )
        )
        await db.flush()
        await record_aggregate_build_bindings(db, aggregate_id)
        db.add_all([
            AggregateColumn(
                aggregate_definition_id=aggregate_id,
                measure_id=ids.root_measure,
                physical_col_name=f"{measure_name}__{stat}",
                stat_type=stat,
                aggregation_function=stat,
            )
            for stat in statistics
        ])
        if "count" in statistics:
            db.add(AggregateColumn(
                aggregate_definition_id=aggregate_id,
                physical_col_name="__row_count__count",
                stat_type="count",
                aggregation_function="count",
            ))
        await db.commit()
    invalidate_aggregate_inventory(ids.root_model)
    return aggregate_id


async def _enable_root_cls(factory, ids: SimpleNamespace) -> uuid.UUID:
    """Attach a live CLS tag to the root measure's source column."""
    persona_id = uuid.uuid4()
    tag_id = uuid.uuid4()
    async with factory() as db:
        db.add(
            Persona(
                id=persona_id,
                model_id=ids.root_model,
                name="Phase 3 restricted",
                slug=f"phase3-restricted-{persona_id.hex[:10]}",
                audience_roles=["member"],
            )
        )
        db.add(
            DataTag(
                id=tag_id,
                model_id=ids.root_model,
                tag_name=f"phase3-cls-{tag_id.hex[:10]}",
            )
        )
        db.add(
            PersonaTagRestriction(
                persona_id=persona_id,
                data_tag_id=tag_id,
            )
        )
        db.add(
            UserAccessBinding(
                id=uuid.uuid4(),
                user_identity="phase3-user",
                role="viewer",
                project_id=ids.project,
                model_id=None,
            )
        )
        await db.flush()
        await db.execute(
            data_tag_columns.insert().values(
                tag_id=tag_id,
                model_column_id=ids.root_value,
            )
        )
        await db.commit()
    return persona_id


async def _create_same_model_restricted_persona(factory, ids: SimpleNamespace) -> uuid.UUID:
    """Create the ordinary member-scoped Persona used by the P3-C6 proof."""
    persona_id = uuid.uuid4()
    async with factory() as db:
        db.add(
            Persona(
                id=persona_id,
                model_id=ids.root_model,
                name="Phase 3 Sales and Budget",
                slug=f"phase3-sales-budget-{persona_id.hex[:10]}",
                audience_roles=["member"],
                included_measure_ids=[
                    str(ids.root_measure),
                    str(ids.other_measure),
                ],
                included_dimension_ids=[
                    str(ids.root_dimension),
                    str(ids.other_dimension),
                    str(ids.root_period_dimension),
                    str(ids.other_period_dimension),
                ],
                included_hierarchy_ids=[],
                default_filters={},
                bypass_row_security=False,
            )
        )
        db.add(
            UserAccessBinding(
                id=uuid.uuid4(),
                user_identity="phase3-user",
                role="viewer",
                project_id=ids.project,
                model_id=None,
            )
        )
        await db.commit()
    return persona_id


def _request(
    ids: SimpleNamespace,
    *,
    row_limit: int | None = None,
    limit: int | None = None,
    offset: int | None = None,
) -> routes.ExecuteRequest:
    window = ""
    if limit is not None:
        window += f" LIMIT {limit}"
    if offset is not None:
        window += f" OFFSET {offset}"
    raw_query = (
        'SELECT "shared_region", SUM("combined_value") AS "combined_value" '
        'FROM "phase3orders" GROUP BY "shared_region"'
        if ids.is_row_aligned else
        'SELECT SUM("combined_value") AS "combined_value" FROM "phase3orders"'
    )
    return routes.ExecuteRequest(
        model_id=str(ids.root_model),
        raw_query=f"{raw_query}{window}",
        protocol="jdbc",
        client_kind="agent",
        force_route="source",
        row_limit=row_limit,
    )


def _sales_budget_request(
    ids: SimpleNamespace,
    *,
    region: int = 101,
    uppercase_order: bool = True,
    persona_id: str | None = None,
) -> routes.ExecuteRequest:
    order_period = "SHARED_PERIOD" if uppercase_order else "shared_period"
    order_region = "SHARED_REGION" if uppercase_order else "shared_region"
    return routes.ExecuteRequest(
        model_id=str(ids.root_model),
        raw_query=(
            'SELECT "shared_period", "shared_region", '
            'SUM("actual_sales") AS "actual_sales", '
            'SUM("budget") AS "budget", '
            'SUM("variance") AS "variance" '
            'FROM "phase3orders" '
            f'WHERE "shared_region" = {region} '
            'GROUP BY "shared_period", "shared_region" '
            f'ORDER BY "{order_period}", "{order_region}" '
            'LIMIT 10 OFFSET 0'
        ),
        protocol="jdbc",
        force_route="source",
        persona_id=persona_id,
    )


def _sales_budget_period_request(
    ids: SimpleNamespace,
    *,
    force_route: str | None = "source",
    region: int | None = None,
    persona_id: str | None = None,
    include_variance: bool = True,
) -> routes.ExecuteRequest:
    """Request the same declared calculation at period grain only."""
    where = f'WHERE "shared_region" = {region} ' if region is not None else ""
    variance = ', SUM("variance") AS "variance"' if include_variance else ""
    return routes.ExecuteRequest(
        model_id=str(ids.root_model),
        raw_query=(
            'SELECT "shared_period", '
            'SUM("actual_sales") AS "actual_sales", '
            'SUM("budget") AS "budget"'
            f'{variance} '
            'FROM "phase3orders" '
            f'{where}'
            'GROUP BY "shared_period" '
            'ORDER BY "shared_period"'
        ),
        protocol="jdbc",
        force_route=force_route,
        persona_id=persona_id,
    )


def _ordinary_request(ids: SimpleNamespace) -> routes.ExecuteRequest:
    return routes.ExecuteRequest(
        model_id=str(ids.root_model),
        raw_query='SELECT SUM("value") AS "value" FROM "phase3orders"',
        protocol="jdbc",
        force_route="source",
    )


async def _measure_connection(factory, ids: SimpleNamespace) -> None:
    """Measure the fixture connection as adding it in the product does.

    Constitution 4.17: an aggregate answers an average only when the connection's
    measured roll-up equals its AVG; an unmeasured connection sends it to source.
    """
    from shared.connection_behaviour import PROFILE_CONFIG_KEY, measure_profile

    async with factory() as db:
        conn = await db.get(ProjectConnection, ids.connection)
        conn.config = {**(conn.config or {}), PROFILE_CONFIG_KEY: await measure_profile(conn, tenant_session=db)}
        await db.commit()


async def _execute(
    factory,
    ids: SimpleNamespace,
    *,
    principal: Principal | None,
    role: str = "tenant_admin",
    request: routes.ExecuteRequest | None = None,
    persona_id: str | None = None,
):
    async with factory() as db:
        reset_request_pins()
        current_user = CurrentUser(
            user_id="phase3-user",
            tenant_id=_TENANT,
            email=_USER,
            role=role,
            roles=[role],
            raw_token="phase3-token",
        )
        response = await routes._handle_execute(
            request or _request(ids),
            db,
            user_identity=_USER,
            principal=principal,
            current_user=current_user,
            service_scope_verified=True,
            persona_id=persona_id,
            tenant_id=_TENANT,
        )
        await db.commit()
        return response


async def _validate(factory, ids: SimpleNamespace, *, principal: Principal | None, request: routes.ExecuteRequest):
    async with factory() as db:
        reset_request_pins()
        current_user = CurrentUser(
            user_id="phase3-user", tenant_id=_TENANT, email=_USER,
            role="tenant_admin", roles=["tenant_admin"], raw_token="phase3-token",
        )
        return await routes._handle_validate(
            request, db, principal=principal, current_user=current_user,
        )


async def _assert_receipt_read_recent_compare(
    factory, ids, receipt_id: str, *, exact_result: bool = False,
):
    """The answer's internal log record was written, in the root model's scope.

    There is no read route for receipts (Bug-11321); the row is read straight
    from the log table.
    """
    from shared.db.runtime import read_execution_receipt

    row = await read_execution_receipt(
        uuid.UUID(str(receipt_id)), tenant_id=_TENANT,
        project_id=ids.project, model_id=ids.root_model,
    )
    assert row is not None
    assert row.payload["scope"]["model_id"] == str(ids.root_model)
    return SimpleNamespace(
        receipt_id=str(row.receipt_id), payload=row.payload,
        exact_result_authorized=exact_result,
    )


@pytest.mark.parametrize(
    ("operator", "expected"),
    [
        ("add", Decimal("122.00")),
        ("div", Decimal("11.20")),
    ],
)
async def test_scalar_composite_executes_real_two_fact_values(operator, expected):
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator=operator)
        response = await _execute(factory, ids, principal=None)

        assert response.rows == [{"combined_value": expected}]
        assert response.columns == ["combined_value"]
        assert response.route_type == "composite"
        assert response.routed_sql is None
        assert response.receipt_id
        assert isinstance(response.rows[0]["combined_value"], Decimal)
        runtime_engine = create_async_engine(_RUNTIME_URL, future=True)
        runtime_factory = async_sessionmaker(runtime_engine, expire_on_commit=False)
        try:
            receipt = await read_execution_receipt(
                uuid.UUID(response.receipt_id),
                tenant_id=_TENANT,
                project_id=ids.project,
                model_id=ids.root_model,
                session_factory=runtime_factory,
            )
            assert receipt is not None
            assert receipt.payload["route"]["type"] == "composite"
            assert receipt.payload["binding"]["operands"]
            assert receipt.payload["observation"]["rows_returned"] == 1
            assert receipt.payload["observation"]["source_elapsed_ms"] >= 0
            assert receipt.payload["observation"]["staging_elapsed_ms"] >= 0
            assert receipt.payload["observation"]["combine_elapsed_ms"] >= 0
        finally:
            await runtime_engine.dispose()


async def _publish_linked_fact_group(factory, schema, ids, *, topology, duplicate_sales=False, apply_rls=False, join_type="inner", nullable_keys=False, extra_join_type=None, ordered_table_ids=False, reverse_join_rows=False, parallel_join_participation=None):
    """Publish the linked graph before any test query pins its snapshot."""
    from shared.db.models import Join

    third_fact = topology != "two"
    budget_table, budget_key, budget_value = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    if ordered_table_ids:
        budget_table = uuid.UUID(int=ids.root_table.int + 1)
    async with factory() as db:
        if nullable_keys:
            root_key = await db.get(ModelColumn, ids.root_region)
            root_key.is_nullable = True
        db.add(ModelTable(
            id=budget_table, model_id=ids.root_model,
            source_id=ids.root_source, table_type="fact",
            physical_name=f"{schema}.phase3_payments_fact", alias="budget",
            display_name="Budget",
        ))
        await db.flush()
        db.add_all([
            ModelColumn(
                id=budget_key, model_table_id=budget_table,
                column_name="region", data_type="text", is_nullable=nullable_keys,
            ),
            ModelColumn(
                id=budget_value, model_table_id=budget_table,
                column_name="value", data_type="numeric", is_nullable=True,
            ),
        ])
        await db.flush()
        db.add_all([
            Measure(
                id=uuid.uuid4(), model_id=ids.root_model, name="budget_value",
                source_column_id=budget_value, measure_type="standard",
                data_type="numeric", default_agg="sum",
            ),
            FactGroupTableBinding(
                id=uuid.uuid4(), fact_group_id=ids.root_group,
                model_table_id=budget_table,
            ),
            Join(
                id=uuid.uuid4(), model_id=ids.root_model,
                left_table_id=ids.root_table, left_column_id=ids.root_region,
                right_table_id=budget_table, right_column_id=budget_key,
                join_type=join_type, cardinality="many_to_many" if duplicate_sales else "one_to_many",
                population_participation="population_defining",
            ),
        ])
        await db.flush()
        extra_facts = [("costs", "cost_value", (7, 8, 9))] if third_fact else []
        if topology == "four":
            extra_facts.append(("fees", "fee_value", (1, 2, 3, 4)))
        for fact_index, (fact_name, measure_name, values) in enumerate(extra_facts):
            cost_table, cost_key, cost_value = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
            if ordered_table_ids:
                cost_table = uuid.UUID(int=ids.root_table.int + 2 + fact_index)
            await db.execute(text(f'CREATE TABLE "{schema}".phase3_{fact_name}_fact (region text, value numeric)'))
            await db.execute(
                text(f'INSERT INTO "{schema}".phase3_{fact_name}_fact (region, value) VALUES (:r, :v)'),
                [{"r": "EMEA", "v": value} for value in values]
                + ([{"r": "APAC", "v": 999}] if apply_rls else []),
            )
            db.add(ModelTable(
                id=cost_table, model_id=ids.root_model, source_id=ids.root_source,
                table_type="fact", physical_name=f"{schema}.phase3_{fact_name}_fact",
                alias=fact_name, display_name=fact_name.title(),
            ))
            await db.flush()
            db.add_all([
                ModelColumn(id=cost_key, model_table_id=cost_table, column_name="region", data_type="text", is_nullable=False),
                ModelColumn(id=cost_value, model_table_id=cost_table, column_name="value", data_type="numeric", is_nullable=True),
            ])
            await db.flush()
            db.add_all([
                Measure(
                    id=uuid.uuid4(), model_id=ids.root_model, name=measure_name,
                    source_column_id=cost_value, measure_type="standard",
                    data_type="numeric", default_agg="sum",
                ),
                FactGroupTableBinding(id=uuid.uuid4(), fact_group_id=ids.root_group, model_table_id=cost_table),
                Join(
                    id=uuid.uuid4(), model_id=ids.root_model,
                    left_table_id=budget_table if topology == "chain" else ids.root_table,
                    left_column_id=budget_key if topology == "chain" else ids.root_region,
                    right_table_id=cost_table, right_column_id=cost_key,
                    join_type=extra_join_type or join_type, cardinality="many_to_many" if duplicate_sales or topology == "chain" else "one_to_many",
                    population_participation="population_defining",
                ),
            ])
            await db.flush()
        if parallel_join_participation:
            db.add(Join(
                id=uuid.UUID(int=2**128 - 1), model_id=ids.root_model,
                left_table_id=ids.root_table, left_column_id=ids.root_value,
                right_table_id=budget_table, right_column_id=budget_value,
                join_type="inner", cardinality="many_to_many",
                population_participation=parallel_join_participation,
            ))
            await db.flush()
        version = await db.get(ModelVersion, ids.root_version)
        snapshot = await snapshot_model(ids.root_model, db)
        if reverse_join_rows:
            assert len(snapshot["joins"]) >= 2
            snapshot["joins"].reverse()
        version.snapshot_json = snapshot
        model = await db.get(Model, ids.root_model)
        model.deploy_epoch += 1
        await db.commit()


@pytest.mark.parametrize("apply_rls,duplicate_sales,topology", [
    (True, True, "two"), (True, True, "branch"), (True, True, "chain"), (True, True, "four"),
    (False, True, "two"),
])
async def test_linked_fact_group_preserves_each_measure_before_fanout(apply_rls, duplicate_sales, topology):
    """P3-C6.1: one source request must not double the Sales measure.

    Validate takes the same admission decision as Execute (Bug-13486): the
    grouped statement Execute answers across the many-to-many link is valid.
    """
    third_fact = topology != "two"
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(
            factory, schema, operator="add",
            root_rows=([{"r": "EMEA", "v": Decimal("100.00")}] * (2 if duplicate_sales else 1)
                       + ([{"r": "APAC", "v": Decimal("777.00")}] if apply_rls else [])),
            other_rows=[
                {"r": "EMEA", "v": Decimal("60.00")},
                {"r": "EMEA", "v": Decimal("40.00")},
            ] + ([{"r": "APAC", "v": Decimal("888.00")}] if apply_rls else []),
        )
        await _publish_linked_fact_group(
            factory, schema, ids, topology=topology,
            duplicate_sales=duplicate_sales, apply_rls=apply_rls,
        )
        response = await _execute(
            factory, ids,
            principal=_ADMIN_PRINCIPAL if apply_rls else None,
            request=routes.ExecuteRequest(
                model_id=str(ids.root_model), protocol="jdbc", force_route="source",
                raw_query=('SELECT SUM("value") AS "sales", SUM("budget_value") AS "budget"'
                           + (', SUM("cost_value") AS "costs"' if third_fact else '')
                           + (', SUM("fee_value") AS "fees"' if topology == "four" else '')
                           + ' FROM "phase3orders"'),
            ),
        )
        expected = {"sales": Decimal("200.00" if duplicate_sales else "100.00"), "budget": Decimal("100.00")}
        if third_fact:
            expected["costs"] = Decimal("24.00")
        if topology == "four":
            expected["fees"] = Decimal("10.00")
        assert response.rows == [expected]
        assert response.columns == list(expected)
        assert response.route_type == "source"
        assert response.receipt_id
        grouped_request = routes.ExecuteRequest(
            model_id=str(ids.root_model), protocol="jdbc", force_route="source",
            raw_query=('SELECT "region", SUM("value") AS "sales", SUM("budget_value") AS "budget"'
                       + (', SUM("cost_value") AS "costs"' if third_fact else '')
                           + (', SUM("fee_value") AS "fees"' if topology == "four" else '')
                       + ', AVG("budget_value") AS "budget_average", COUNT("value") AS "sales_count"'
                       + ' FROM "phase3orders" GROUP BY "region" HAVING SUM("value") > 50 ORDER BY "region" LIMIT 5'),
        )
        grouped_response = await _execute(
            factory, ids,
            principal=_ADMIN_PRINCIPAL if apply_rls else None,
            request=grouped_request,
        )
        grouped_expected = {"region": "EMEA", **expected, "budget_average": Decimal("50.00"), "sales_count": 2 if duplicate_sales else 1}
        assert grouped_response.rows == [grouped_expected]
        assert grouped_response.columns == list(grouped_expected)
        assert grouped_response.route_type == "source"
        assert grouped_response.receipt_id
        if topology == "two" and duplicate_sales:
            validation = await _validate(
                factory, ids, principal=_ADMIN_PRINCIPAL if apply_rls else None,
                request=grouped_request,
            )
            assert (validation.ok, validation.errors) == (True, [])
            count_response = await _execute(
                factory, ids,
                principal=_ADMIN_PRINCIPAL if apply_rls else None,
                request=routes.ExecuteRequest(
                    model_id=str(ids.root_model), protocol="jdbc", force_route="source",
                    raw_query='SELECT COUNT(*) AS "rows" FROM "phase3orders"',
                ),
            )
            # Either eligible base has two EMEA rows. A flat join counts four.
            assert count_response.rows == [{"rows": 2}]
            assert count_response.columns == ["rows"]
            assert count_response.route_type == "source"


async def _enable_user_mapping_rule(factory, schema, ids, *, mapped_region: str = "EMEA") -> None:
    """Replace the fixture's role rule with a user-mapping rule on ``region``.

    The mapping table's value column is also named ``region``: the shape where a
    security column name occurs inside the compiled mapping subquery.
    """
    mapping_table = uuid.uuid4()
    async with factory() as db:
        await db.execute(text(
            f'CREATE TABLE "{schema}".phase3_user_region_map (user_id text, region text)'
        ))
        await db.execute(
            text(f'INSERT INTO "{schema}".phase3_user_region_map (user_id, region) VALUES (:u, :r)'),
            [{"u": _USER, "r": mapped_region}, {"u": "someone-else@example.test", "r": "APAC"}],
        )
        db.add(ModelTable(
            id=mapping_table, model_id=ids.root_model, source_id=ids.root_source,
            table_type="dim_detail", physical_name=f"{schema}.phase3_user_region_map",
            alias="user_region_map", display_name="User region map",
        ))
        role_rule = await db.get(RowSecurityRule, ids.root_rule)
        role_rule.is_enabled = False
        await db.flush()
        db.add(RowSecurityRule(
            id=uuid.uuid4(), model_id=ids.root_model, name="Mapped regions",
            dimension_path="region", rule_type="user_mapping",
            mapping_table_id=mapping_table, mapping_user_column="user_id",
            mapping_value_column="region", is_enabled=True,
        ))
        await db.commit()


async def test_user_mapping_rls_keeps_the_mapping_subquery_uncorrelated():
    """Bug (RLS bypass): owner qualification must not reach into the mapping subquery.

    Qualifying the subquery's own ``region`` with the fact alias correlates it
    (``region IN (SELECT fact.region FROM map WHERE user_id = ...)``), which is
    true for every row once the user has any mapping row.
    """
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(
            factory, schema, operator="add",
            root_rows=[{"r": "EMEA", "v": Decimal("100.00")}, {"r": "APAC", "v": Decimal("777.00")}],
        )
        await _enable_user_mapping_rule(factory, schema, ids)
        response = await _execute(
            factory, ids,
            principal=_ADMIN_PRINCIPAL,
            request=routes.ExecuteRequest(
                model_id=str(ids.root_model), protocol="jdbc", force_route="source",
                raw_query='SELECT "region", SUM("value") AS "value" FROM "phase3orders" GROUP BY "region" ORDER BY "region"',
            ),
        )
        assert response.rows == [{"region": "EMEA", "value": Decimal("100.00")}]


async def test_user_mapping_rls_with_a_column_the_mapping_table_lacks_refuses():
    """Bug-10468: a misconfigured rule whose value column is missing from the
    mapping table (but present on the fact) must not correlate the subquery to
    the outer row and serve every row; the qualified column fails instead."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(
            factory, schema, operator="add",
            root_rows=[{"r": "EMEA", "v": Decimal("100.00")}, {"r": "APAC", "v": Decimal("777.00")}],
        )
        await _enable_user_mapping_rule(factory, schema, ids)
        async with factory() as db:
            await db.execute(text(
                f'ALTER TABLE "{schema}".phase3_user_region_map RENAME COLUMN region TO mapped_region'
            ))
            await db.commit()
        with pytest.raises(Exception):
            await _execute(
                factory, ids,
                principal=_ADMIN_PRINCIPAL,
                request=routes.ExecuteRequest(
                    model_id=str(ids.root_model), protocol="jdbc", force_route="source",
                    raw_query='SELECT "region", SUM("value") AS "value" FROM "phase3orders" GROUP BY "region"',
                ),
            )


@pytest.mark.parametrize("force_route", [None])
async def test_linked_fact_group_user_mapping_rls_scopes_each_measure(force_route):
    """Bug-10316: the compiler's user-mapping semijoin reaches the exact linked-fact SQL.

    Independently computed: the mapped user sees EMEA only, so Sales is the two
    equal 100 rows (200) and Budget 60 + 40 (100); APAC rows are denied.
    """
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(
            factory, schema, operator="add",
            root_rows=[{"r": "EMEA", "v": Decimal("100.00")}] * 2 + [{"r": "APAC", "v": Decimal("777.00")}],
            other_rows=[
                {"r": "EMEA", "v": Decimal("60.00")},
                {"r": "EMEA", "v": Decimal("40.00")},
                {"r": "APAC", "v": Decimal("888.00")},
            ],
        )
        await _publish_linked_fact_group(factory, schema, ids, topology="two")
        await _enable_user_mapping_rule(factory, schema, ids)
        principal = _ADMIN_PRINCIPAL
        grouped = await _execute(
            factory, ids, principal=principal,
            request=routes.ExecuteRequest(
                model_id=str(ids.root_model), protocol="jdbc", force_route=force_route,
                raw_query=('SELECT "region", SUM("value") AS "sales", SUM("budget_value") AS "budget" '
                           'FROM "phase3orders" GROUP BY "region" ORDER BY "region"'),
            ),
        )
        assert grouped.rows == [{"region": "EMEA", "sales": Decimal("200.00"), "budget": Decimal("100.00")}]
        assert grouped.route_type == "source"
        total = await _execute(
            factory, ids, principal=principal,
            request=routes.ExecuteRequest(
                model_id=str(ids.root_model), protocol="jdbc", force_route=force_route,
                raw_query='SELECT SUM("value") AS "sales", SUM("budget_value") AS "budget" FROM "phase3orders"',
            ),
        )
        assert total.rows == [{"sales": Decimal("200.00"), "budget": Decimal("100.00")}]


@pytest.mark.parametrize("join_type,root_rows,budget_rows,apply_rls,expected", [
    ("inner", [("EMEA", 100), (None, 7)], [("US", 60), (None, 9)], False, (None, None)),
    ("left", [("EMEA", 100), (None, 7)], [("US", 60), (None, 9)], False, (107, None)),
    ("right", [("EMEA", 100), (None, 7)], [("US", 60), (None, 9)], False, (None, 69)),
    ("full", [("EMEA", 100), (None, 7)], [("US", 60), (None, 9)], False, (107, 69)),
    ("right", [], [("EMEA", 60)], False, (None, 60)),
    ("inner", [("APAC", 100)], [("APAC", 60)], True, (None, None)),
])
async def test_linked_fact_group_sparse_null_and_empty_population(join_type, root_rows, budget_rows, apply_rls, expected):
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add")
        async with factory() as db:
            for table_name, rows in (("phase3_orders_fact", root_rows), ("phase3_payments_fact", budget_rows)):
                await db.execute(text(f'ALTER TABLE "{schema}"."{table_name}" ALTER COLUMN region DROP NOT NULL'))
                await db.execute(text(f'TRUNCATE TABLE "{schema}"."{table_name}"'))
                if rows:
                    await db.execute(
                        text(f'INSERT INTO "{schema}"."{table_name}" (region, value) VALUES (:r, :v)'),
                        [{"r": key, "v": value} for key, value in rows],
                    )
            await db.commit()
        await _publish_linked_fact_group(
            factory, schema, ids, topology="two", join_type=join_type, nullable_keys=True,
        )
        response = await _execute(
            factory, ids,
            principal=_ADMIN_PRINCIPAL if apply_rls else None,
            request=routes.ExecuteRequest(
                model_id=str(ids.root_model), protocol="jdbc", force_route="source",
                raw_query='SELECT SUM("value") AS "sales", SUM("budget_value") AS "budget" FROM "phase3orders"',
            ),
        )
        assert response.rows == [{"sales": expected[0], "budget": expected[1]}]
        assert response.columns == ["sales", "budget"]
        assert response.route_type == "source"
        assert response.receipt_id


@pytest.mark.parametrize("reverse_join_rows", [False, True])
async def test_linked_fact_group_field_order_keeps_mixed_join_population(reverse_join_rows):
    from itertools import permutations
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(
            factory, schema, operator="add",
            root_rows=[{"r": "EMEA", "v": 100}, {"r": "APAC", "v": 777}],
            other_rows=[{"r": "EMEA", "v": 60}, {"r": "EMEA", "v": 40}],
        )
        await _publish_linked_fact_group(
            factory, schema, ids, topology="chain", join_type="left",
            extra_join_type="inner", ordered_table_ids=True, reverse_join_rows=reverse_join_rows,
        )
        fields = [('value', 'sales'), ('budget_value', 'budget'), ('cost_value', 'costs')]
        for order in permutations(fields):
            response = await _execute(
                factory, ids, principal=None,
                request=routes.ExecuteRequest(
                    model_id=str(ids.root_model), protocol="jdbc", force_route="source",
                    raw_query='SELECT ' + ', '.join(f'SUM("{field}") AS "{alias}"' for field, alias in order) + ' FROM "phase3orders"',
                ),
            )
            assert response.rows == [{"sales": 100, "budget": 100, "costs": 24}]
            assert response.columns == [alias for _, alias in order]


@pytest.mark.parametrize("reverse_join_rows", [False, True])
@pytest.mark.parametrize("mandatory", [False, True])
async def test_linked_fact_group_alternative_paths_keep_population_contract(reverse_join_rows, mandatory):
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(
            factory, schema, operator="add",
            root_rows=[{"r": "EMEA", "v": 100}],
            other_rows=[{"r": "EMEA", "v": 60}, {"r": "EMEA", "v": 40}],
        )
        await _publish_linked_fact_group(
            factory, schema, ids, topology="two", ordered_table_ids=True,
            reverse_join_rows=reverse_join_rows,
            parallel_join_participation="population_defining" if mandatory else "enrichment_only",
        )
        request = routes.ExecuteRequest(
            model_id=str(ids.root_model), protocol="jdbc", force_route="source",
            raw_query='SELECT SUM("value") AS "sales", SUM("budget_value") AS "budget" FROM "phase3orders"',
        )
        async with factory() as db:
            version = await db.get(ModelVersion, ids.root_version)
            relationship_ids = [join["id"] for join in version.snapshot_json["joins"]]
        with pytest.raises(HTTPException) as error:
            await _execute(factory, ids, principal=None, request=request)
        assert error.value.status_code == 422
        assert "Ambiguous join path" in str(error.value.detail)
        for relationship_id in relationship_ids:
            assert str(relationship_id) in str(error.value.detail)

        # Removing the competing relationship makes the intended population
        # unambiguous, regardless of its previous participation declaration.
        async with factory() as db:
            await db.execute(delete(Join).where(Join.id == uuid.UUID(int=2**128 - 1)))
            version = await db.get(ModelVersion, ids.root_version)
            version.snapshot_json = await snapshot_model(ids.root_model, db)
            model = await db.get(Model, ids.root_model)
            model.deploy_epoch += 1
            await db.commit()
        invalidate(ids.root_model)
        response = await _execute(factory, ids, principal=None, request=request)
        assert response.rows == [{"sales": 100, "budget": 100}]
        assert response.columns == ["sales", "budget"]


@pytest.mark.parametrize("reverse", [False, True])
async def test_linked_facts_match_all_key_pairs_including_a_calculated_key(reverse):
    """Bug-14006: two equal region keys can still differ on the calculated account."""
    from shared.db.models import Join, UserDefinedAttribute

    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(
            factory, schema, operator="add",
            root_rows=[{"r": "EMEA", "v": 100}, {"r": "EMEA", "v": 300}],
            other_rows=[{"r": "EMEA", "v": 10}, {"r": "EMEA", "v": 20}, {"r": "APAC", "v": 30}],
        )
        await _publish_linked_fact_group(factory, schema, ids, topology="two")
        async with factory() as db:
            join = await db.scalar(select(Join).where(Join.model_id == ids.root_model))
            budget_measure = await db.scalar(select(Measure).where(
                Measure.model_id == ids.root_model, Measure.name == "budget_value",
            ))
            account = UserDefinedAttribute(
                model_id=ids.root_model, table_id=ids.root_table, name="scaled_account",
                expression="value / 10", output_data_type="numeric", validated=True,
            )
            db.add(account)
            await db.flush()
            def operand(kind, key_id):
                return {"kind": kind, "id": str(key_id)}
            pairs = [
                (operand("physical", join.left_column_id), operand("physical", join.right_column_id)),
                (operand("user_defined", account.id), operand("physical", budget_measure.source_column_id)),
            ]
            join.key_pairs = [{"left": b, "right": a} if reverse else {"left": a, "right": b} for a, b in pairs]
            if reverse:
                join.left_table_id, join.right_table_id = join.right_table_id, join.left_table_id
            join.left_column_id = join.right_column_id = None
            await db.flush()
            version = await db.get(ModelVersion, ids.root_version)
            version.snapshot_json = await snapshot_model(ids.root_model, db)
            model = await db.get(Model, ids.root_model)
            model.deploy_epoch += 1
            await db.commit()
        response = await _execute(factory, ids, principal=None, request=routes.ExecuteRequest(
            model_id=str(ids.root_model), protocol="jdbc", force_route="source",
            raw_query='SELECT SUM("value") AS "sales", SUM("budget_value") AS "budget" FROM "phase3orders"',
        ))
        assert response.rows == [{"sales": 100, "budget": 10}]


async def test_keyless_fact_with_unchosen_parallel_paths_refuses_only_the_joined_query():
    """Bug-13707: neither path may win by UUID when the report needs the relationship."""
    from shared.db.models import Join

    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(
            factory, schema, operator="add",
            root_rows=[{"r": "EMEA", "v": 100}], other_rows=[{"r": "EMEA", "v": 10}],
        )
        await _publish_linked_fact_group(factory, schema, ids, topology="two",
                                         parallel_join_participation="enrichment_only")
        async with factory() as db:
            joins = (await db.scalars(select(Join).where(Join.model_id == ids.root_model))).all()
            for join in joins:
                join.population_participation = "enrichment_only"
            await db.flush()
            version = await db.get(ModelVersion, ids.root_version)
            version.snapshot_json = await snapshot_model(ids.root_model, db)
            model = await db.get(Model, ids.root_model)
            model.deploy_epoch += 1
            await db.commit()
        base = await _execute(factory, ids, principal=None, request=routes.ExecuteRequest(
            model_id=str(ids.root_model), protocol="jdbc", raw_query='SELECT SUM("value") AS sales FROM "phase3orders"',
        ))
        assert base.rows == [{"sales": 100}]
        with pytest.raises(HTTPException) as refused:
            await _execute(factory, ids, principal=None, request=routes.ExecuteRequest(
                model_id=str(ids.root_model), protocol="jdbc",
                raw_query='SELECT SUM("value"), SUM("budget_value") FROM "phase3orders"',
            ))
        assert refused.value.status_code == 422
        assert "Two join paths" in str(refused.value.detail)
        assert all(str(join.id) in str(refused.value.detail) for join in joins)


async def test_linked_fact_group_exact_percentile_uses_physical_budget_rows():
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(
            factory, schema, operator="add",
            root_rows=[{"r": "EMEA", "v": 100}, {"r": "EMEA", "v": 100}, {"r": "US", "v": 200}],
            other_rows=[{"r": "EMEA", "v": 10}, {"r": "US", "v": 40}],
        )
        await _publish_linked_fact_group(factory, schema, ids, topology="two", duplicate_sales=True)
        response = await _execute(
            factory, ids, principal=None,
            request=routes.ExecuteRequest(
                model_id=str(ids.root_model), protocol="jdbc", force_route="source",
                raw_query='SELECT SUM("value") AS "sales", PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY "budget_value") AS "median_budget" FROM "phase3orders"',
            ),
        )
        assert response.rows == [{"sales": 400, "median_budget": 25}]
        assert response.columns == ["sales", "median_budget"]
        assert response.route_type == "source"
        assert response.receipt_id


@pytest.mark.parametrize("apply_rls", [True])
@pytest.mark.parametrize("grouped", [False, True])
async def test_linked_fact_group_ordinary_request_needs_no_route_override(apply_rls, grouped):
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(
            factory, schema, operator="add",
            root_rows=[{"r": "EMEA", "v": 100}, {"r": "EMEA", "v": 100}, {"r": "APAC", "v": 777}],
            other_rows=[{"r": "EMEA", "v": 60}, {"r": "EMEA", "v": 40}, {"r": "APAC", "v": 888}],
        )
        await _publish_linked_fact_group(factory, schema, ids, topology="two", duplicate_sales=True)
        response = await _execute(
            factory, ids,
            principal=_ADMIN_PRINCIPAL if apply_rls else None,
            request=routes.ExecuteRequest(
                model_id=str(ids.root_model), protocol="jdbc",
                raw_query=('SELECT ' + ('"region", ' if grouped else '')
                           + 'SUM("value") AS "sales", SUM("budget_value") AS "budget" FROM "phase3orders"'
                           + (' GROUP BY "region" ORDER BY "region"' if grouped else '')),
            ),
        )
        if grouped:
            expected = ([] if apply_rls else [{"region": "APAC", "sales": 777, "budget": 888}])
            expected.append({"region": "EMEA", "sales": 200, "budget": 100})
        else:
            expected = [{"sales": 200 if apply_rls else 977, "budget": 100 if apply_rls else 988}]
        assert response.rows == expected
        assert response.route_type == "source"
        assert response.receipt_id


@pytest.mark.parametrize("force_route", ["raw"])
async def test_linked_fact_group_default_raw_and_source_return_the_same_answer(force_route):
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(
            factory, schema, operator="add",
            root_rows=[{"r": "EMEA", "v": 100}, {"r": "EMEA", "v": 100}],
            other_rows=[{"r": "EMEA", "v": 60}, {"r": "EMEA", "v": 40}],
        )
        await _publish_linked_fact_group(factory, schema, ids, topology="two", duplicate_sales=True)
        response = await _execute(
            factory, ids, principal=None,
            request=routes.ExecuteRequest(
                model_id=str(ids.root_model), protocol="jdbc", force_route=force_route,
                raw_query='SELECT SUM("value") AS "sales", SUM("budget_value") AS "budget" FROM "phase3orders"',
            ),
        )
        assert response.rows == [{"sales": 200, "budget": 100}]
        assert response.columns == ["sales", "budget"]
        assert response.route_type == "source"
        assert response.receipt_id


async def test_linked_fact_group_forced_aggregate_reports_unsuitable_result():
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(
            factory, schema, operator="add",
            root_rows=[{"r": "EMEA", "v": 100}],
            other_rows=[{"r": "EMEA", "v": 60}, {"r": "EMEA", "v": 40}],
        )
        await _publish_linked_fact_group(factory, schema, ids, topology="two")
        with pytest.raises(HTTPException) as error:
            await _execute(
                factory, ids, principal=None,
                request=routes.ExecuteRequest(
                    model_id=str(ids.root_model), protocol="jdbc", force_route="aggregate",
                    raw_query='SELECT SUM("value") AS "sales", SUM("budget_value") AS "budget" FROM "phase3orders"',
                ),
            )
        assert error.value.status_code == 422
        assert error.value.detail["error_type"] == "no_aggregate_match"


async def test_linked_fact_group_matching_aggregate_matches_source_answer():
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(
            factory, schema, operator="add",
            root_rows=[{"r": "EMEA", "v": 100}, {"r": "EMEA", "v": 100}],
            other_rows=[{"r": "EMEA", "v": 60}, {"r": "EMEA", "v": 40}],
        )
        await _publish_linked_fact_group(factory, schema, ids, topology="two", duplicate_sales=True)
        request = dict(
            model_id=str(ids.root_model), protocol="jdbc",
            raw_query='SELECT "region", SUM("value") AS "sales", SUM("value") / 400 AS "share" FROM "phase3orders" GROUP BY "region"',
        )
        source = await _execute(factory, ids, principal=None, request=routes.ExecuteRequest(**request, force_route="source"))
        # A division is numeric on every route: 200 / 400 is a half, not zero.
        assert source.rows == [{"region": "EMEA", "sales": 200, "share": Decimal("0.5")}]
        unmatched = await _execute(factory, ids, principal=None, request=routes.ExecuteRequest(**request))
        assert unmatched.rows == source.rows
        assert unmatched.route_type == "source"
        async with factory() as db:
            misses = (await db.execute(select(QueryMissLog).where(
                QueryMissLog.model_id == ids.root_model,
            ))).scalars().all()
            assert len(misses) == 1
            assert misses[0].requested_measures == ["value"]

        aggregate_id, target_id = uuid.uuid4(), uuid.uuid4()
        physical_table = f"phase3_linked_aggregate_{uuid.uuid4().hex}"
        async with factory() as db:
            await db.execute(text(
                f'CREATE TABLE "{schema}"."{physical_table}" AS '
                f'SELECT r.region, SUM(r.value) AS "value__sum" '
                f'FROM "{schema}"."phase3_orders_fact" r '
                f'WHERE EXISTS (SELECT 1 FROM "{schema}"."phase3_payments_fact" b '
                f'WHERE b.region = r.region) GROUP BY r.region'
            ))
            db.add(DataTarget(
                id=target_id, model_id=ids.root_model,
                project_connection_id=ids.connection, target_type="postgresql",
                display_name="Linked aggregate target", config={"schema": schema},
            ))
            await db.flush()
            db.add(AggregateDefinition(
                id=aggregate_id, model_id=ids.root_model, target_id=target_id,
                physical_table_name=physical_table, target_schema=schema,
                status="fresh", grain=["region"], grain_physical_cols=["region"],
                built_for_version_id=ids.root_version, built_for_epoch=2,
                last_refreshed_at=datetime.now(timezone.utc), is_stale=False,
                creation_reason="manual",
            ))
            await db.flush()
            await record_aggregate_build_bindings(db, aggregate_id)
            db.add(AggregateColumn(
                aggregate_definition_id=aggregate_id, measure_id=ids.root_measure,
                physical_col_name="value__sum", stat_type="sum", aggregation_function="sum",
            ))
            await db.commit()
        invalidate_aggregate_inventory(ids.root_model)

        served = await _execute(factory, ids, principal=None, request=routes.ExecuteRequest(**request, force_route="aggregate"))
        assert served.rows == source.rows
        assert served.route_type == "aggregate"


@pytest.mark.parametrize("semantic_collision", [False, True])
async def test_aggregate_build_statistics_bind_the_selected_measure(semantic_collision):
    """Test escape / Guard / Tier: T3.

    Bug-11623: the statistics and quantile build columns named the physical
    column. Two measures read ``extra``, so that name is ambiguous to the
    binder; with a measure semantically named ``extra`` over another column it
    bound that measure and stored its statistics. The built table must hold the
    selected measure's numbers.

    A measure whose declared output is a percentile (a p50 default, a
    calculated measure over one, a per-row calculation aggregated as p50) is
    built as that exact percentile over its referenced measures, beside the
    optional quantile companions of the SUM/AVG measures.
    """
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(
            factory, schema, operator="add",
            root_rows=[{"r": "EMEA", "v": 1}, {"r": "EMEA", "v": 2}, {"r": "EMEA", "v": 6}],
            other_rows=[{"r": "EMEA", "v": 1}],
        )
        extra_column, gross_id, gross_avg_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        median_id, median_x2_id, x2_median_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        async with factory() as db:
            await db.execute(text(
                f'ALTER TABLE "{schema}".phase3_orders_fact ADD COLUMN extra numeric'
            ))
            await db.execute(text(
                f'UPDATE "{schema}".phase3_orders_fact SET extra = value * value * 10'
            ))
            db.add(ModelColumn(
                id=extra_column, model_table_id=ids.root_table,
                column_name="extra", data_type="numeric", is_nullable=True,
            ))
            await db.flush()
            measures = [
                Measure(
                    id=gross_id, model_id=ids.root_model, name="gross",
                    source_column_id=extra_column, measure_type="standard",
                    data_type="numeric", default_agg="sum",
                ),
                Measure(
                    id=gross_avg_id, model_id=ids.root_model, name="gross_avg",
                    source_column_id=extra_column, measure_type="standard",
                    data_type="numeric", default_agg="avg",
                ),
                Measure(
                    id=median_id, model_id=ids.root_model, name="gross_median",
                    source_column_id=extra_column, measure_type="standard",
                    data_type="numeric", default_agg="p50", is_additive=False,
                ),
                Measure(
                    id=median_x2_id, model_id=ids.root_model, name="gross_median_x2",
                    measure_type="calculated", data_type="numeric", default_agg="sum",
                    expression='measure("gross_median") * 2',
                    calc_agg_mode="expression_as_written", is_additive=False,
                ),
                Measure(
                    id=x2_median_id, model_id=ids.root_model, name="gross_x2_median",
                    measure_type="calculated", data_type="numeric", default_agg="p50",
                    expression='measure("gross") * 2',
                    calc_agg_mode="per_row_then_aggregate", is_additive=False,
                ),
            ]
            if semantic_collision:
                measures.append(Measure(
                    id=uuid.uuid4(), model_id=ids.root_model, name="extra",
                    source_column_id=ids.root_value, measure_type="standard",
                    data_type="numeric", default_agg="sum",
                ))
            db.add_all(measures)
            await db.flush()
            version = await db.get(ModelVersion, ids.root_version)
            version.snapshot_json = await snapshot_model(ids.root_model, db)
            model = await db.get(Model, ids.root_model)
            model.deploy_epoch += 1
            await db.commit()
        invalidate(ids.root_model)

        layout = ResolvedAggregateLayout(
            grain_cols=[ResolvedGrainCol(
                logical_name="region", dimension_id=ids.root_dimension,
                source_table_id=ids.root_table, source_column_name="region",
                physical_col_name="region",
            )],
            measure_cols=[
                ResolvedMeasureCol(
                    measure_id=gross_id, measure_name="gross",
                    stat_type="sum", aggregation_function="sum",
                    source_table_id=ids.root_table, source_column_name="extra",
                    physical_col_name="gross__sum",
                ),
                ResolvedMeasureCol(
                    measure_id=gross_avg_id, measure_name="gross_avg",
                    stat_type="avg", aggregation_function="avg",
                    source_table_id=ids.root_table, source_column_name="extra",
                    physical_col_name="gross_avg__avg",
                ),
                ResolvedMeasureCol(
                    measure_id=median_id, measure_name="gross_median",
                    stat_type="p50", aggregation_function="p50",
                    source_table_id=ids.root_table, source_column_name="extra",
                    physical_col_name="gross_median__p50",
                ),
                ResolvedMeasureCol(
                    measure_id=median_x2_id, measure_name="gross_median_x2",
                    stat_type="calculated", aggregation_function="calculated",
                    source_table_id=None, source_column_name=None,
                    physical_col_name="gross_median_x2__calculated",
                ),
                ResolvedMeasureCol(
                    measure_id=x2_median_id, measure_name="gross_x2_median",
                    stat_type="p50", aggregation_function="p50",
                    source_table_id=None, source_column_name=None,
                    physical_col_name="gross_x2_median__p50",
                ),
            ],
        )
        built = [measure for measure in measures if measure.name != "extra"]
        raw_query, columns = build_aggregate_model_query(
            model_slug="phase3orders", layout=layout, measures=built,
            include_quantiles=True, include_stats=True, measure_catalog=measures,
        )
        async with factory() as db:
            reset_request_pins()
            explanation = await routes._handle_explain(
                routes.ExecuteRequest(
                    model_id=str(ids.root_model), protocol="jdbc",
                    force_route="source", canonical_sql=True, raw_query=raw_query,
                ),
                db, principal=None,
            )
            physical_table = f"phase3_stat_build_{uuid.uuid4().hex}"
            await db.execute(text(
                f'CREATE TABLE "{schema}"."{physical_table}" AS '
                + explanation.rewritten_query
            ))
            stored = (await db.execute(text(
                "SELECT " + ", ".join(f'"{name}"' for name in columns)
                + f' FROM "{schema}"."{physical_table}"'
            ))).mappings().one()
            expected_sql = {
                "sum": "SUM(extra)", "avg": "AVG(extra)", "count": "COUNT(*)",
                "p50": "PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY extra)",
                **{stat: template.format(ref="extra") for stat, template in STAT_SQL_TEMPLATES.items()},
            }
            by_column = {
                "gross_median_x2__calculated": "PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY extra) * 2",
                "gross_x2_median__p50": "PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY extra * 2)",
            }
            measure_columns = [name for name in columns if name != "region"]
            expected = (await db.execute(text(
                "SELECT " + ", ".join(
                    f'{by_column.get(name) or expected_sql[name.rsplit("__", 1)[1]]} AS "{name}"'
                    for name in measure_columns
                )
                + f' FROM "{schema}".phase3_orders_fact GROUP BY region'
            ))).mappings().one()
        assert {
            "gross__stddev_pop", "gross_avg__p50", "gross__p50", "gross_median__p50",
            "gross_median_x2__calculated", "gross_x2_median__p50",
        } <= set(columns)
        assert float(stored["gross_median_x2__calculated"]) == pytest.approx(80.0)
        assert stored["region"] == "EMEA"
        for name in measure_columns:
            assert float(stored[name]) == pytest.approx(float(expected[name])), name


async def test_multigroup_linked_fact_aggregate_build_row_count_and_serve():
    """Bug-10438: the build count belongs to the selected linked population."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(
            factory, schema, operator="add",
            root_rows=[{"r": "EMEA", "v": 100}],
            other_rows=[{"r": "EMEA", "v": 100}],
        )
        await _publish_linked_fact_group(factory, schema, ids, topology="two")

        # The linked Orders/Payments population coexists with an independent
        # fact group, as it does in budget_vs_actual.
        # Bug-10891: the independent fact table's id sorts before every other
        # table, so the model-wide anchor (first fact table by id) is outside
        # the linked group on every run, not only on half of them.
        other_table = uuid.UUID("00000000-0000-4000-8000-" + uuid.uuid4().hex[:12])
        other_column, other_group = uuid.uuid4(), uuid.uuid4()
        persona_id = uuid.uuid4()
        async with factory() as db:
            linked_measure = (await db.execute(select(Measure).where(
                Measure.model_id == ids.root_model,
                Measure.name == "budget_value",
            ))).scalar_one()
            linked_column = await db.get(ModelColumn, linked_measure.source_column_id)
            await db.execute(text(
                f'ALTER TABLE "{schema}".phase3_payments_fact '
                'RENAME COLUMN value TO budget_value'
            ))
            linked_column.column_name = "budget_value"
            linked_measure_id = linked_measure.id
            await db.execute(text(
                f'CREATE TABLE "{schema}".independent_fact (other_value numeric)'
            ))
            db.add(ModelTable(
                id=other_table, model_id=ids.root_model, source_id=ids.root_source,
                table_type="fact", physical_name=f"{schema}.independent_fact",
                alias="independent_fact", display_name="Independent",
            ))
            db.add(FactGroup(
                id=other_group, model_id=ids.root_model,
                name="Independent", slug="independent",
            ))
            await db.flush()
            db.add(ModelColumn(
                id=other_column, model_table_id=other_table,
                column_name="other_value", data_type="numeric",
            ))
            await db.flush()
            db.add_all([
                FactGroupTableBinding(
                    id=uuid.uuid4(), fact_group_id=other_group,
                    model_table_id=other_table,
                ),
                Measure(
                    id=uuid.uuid4(), model_id=ids.root_model, name="other_value",
                    source_column_id=other_column, measure_type="standard",
                    data_type="numeric", default_agg="sum",
                ),
                Persona(
                    id=persona_id, model_id=ids.root_model,
                    name="Orders only", slug="orders-only",
                    included_measure_ids=[str(ids.root_measure), str(linked_measure_id)],
                    included_dimension_ids=[str(ids.root_dimension)],
                ),
            ])
            await db.flush()
            version = await db.get(ModelVersion, ids.root_version)
            version.snapshot_json = await snapshot_model(ids.root_model, db)
            model = await db.get(Model, ids.root_model)
            model.deploy_epoch += 1
            epoch = model.deploy_epoch
            await db.commit()
        invalidate(ids.root_model)

        layout = ResolvedAggregateLayout(
            grain_cols=[ResolvedGrainCol(
                logical_name="region", dimension_id=ids.root_dimension,
                source_table_id=ids.root_table, source_column_name="region",
                physical_col_name="region",
            )],
            measure_cols=[
                ResolvedMeasureCol(
                    measure_id=ids.root_measure, measure_name="value",
                    stat_type="sum", aggregation_function="sum",
                    source_table_id=ids.root_table, source_column_name="value",
                    physical_col_name="value__sum",
                ),
                ResolvedMeasureCol(
                    measure_id=linked_measure_id, measure_name="budget_value",
                    stat_type="sum", aggregation_function="sum",
                    source_table_id=linked_column.model_table_id,
                    source_column_name="budget_value",
                    physical_col_name="budget_value__sum",
                ),
            ],
        )
        raw_query, columns = build_aggregate_model_query(
            model_slug="phase3orders", layout=layout, measures=[],
        )
        assert columns == ("region", "value__sum", "budget_value__sum", "__row_count__count")
        async with factory() as db:
            persona = await db.get(Persona, persona_id)
            reset_request_pins()
            explanation = await routes._handle_explain(
                routes.ExecuteRequest(
                    model_id=str(ids.root_model), protocol="jdbc",
                    force_route="source", canonical_sql=True, raw_query=raw_query,
                ),
                db, persona_id=str(persona_id), persona=persona,
            )
            assert explanation.route_type == "source"
            assert explanation.rewritten_query
            # Materialise the exact governed SQL, then inspect the stored row.
            physical_table = f"phase3_linked_build_{uuid.uuid4().hex}"
            await db.execute(text(
                f'CREATE TABLE "{schema}"."{physical_table}" AS '
                + explanation.rewritten_query
            ))
            rows = (await db.execute(text(
                f'SELECT region, "value__sum", "budget_value__sum", "__row_count__count" '
                f'FROM "{schema}"."{physical_table}"'
            ))).all()
            assert rows == [("EMEA", Decimal("100"), Decimal("100"), 1)]
            target_id, aggregate_id = uuid.uuid4(), uuid.uuid4()
            db.add(DataTarget(
                id=target_id, model_id=ids.root_model,
                project_connection_id=ids.connection, target_type="postgresql",
                display_name="Built aggregate target", config={"schema": schema},
            ))
            await db.flush()
            db.add(AggregateDefinition(
                id=aggregate_id, model_id=ids.root_model, target_id=target_id,
                physical_table_name=physical_table, target_schema=schema,
                status="fresh", grain=["region"], grain_physical_cols=["region"],
                built_for_version_id=ids.root_version, built_for_epoch=epoch,
                last_refreshed_at=datetime.now(timezone.utc), is_stale=False,
                creation_reason="manual",
            ))
            await db.flush()
            await record_aggregate_build_bindings(db, aggregate_id)
            db.add(AggregateColumn(
                aggregate_definition_id=aggregate_id, measure_id=ids.root_measure,
                physical_col_name="value__sum", stat_type="sum", aggregation_function="sum",
            ))
            db.add(AggregateColumn(
                aggregate_definition_id=aggregate_id, measure_id=linked_measure_id,
                physical_col_name="budget_value__sum", stat_type="sum", aggregation_function="sum",
            ))
            await db.commit()
        invalidate_aggregate_inventory(ids.root_model)
        query = dict(
            model_id=str(ids.root_model), protocol="jdbc",
            raw_query=('SELECT "region", SUM("value") AS "sales", '
                       'SUM("budget_value") AS "payments" '
                       'FROM "phase3orders" GROUP BY "region"'),
        )
        source = await _execute(factory, ids, principal=None, request=routes.ExecuteRequest(**query, force_route="source"))
        served = await _execute(factory, ids, principal=None, request=routes.ExecuteRequest(**query, force_route="aggregate"))
        assert served.route_type == "aggregate"
        assert served.rows == source.rows == [
            {"region": "EMEA", "sales": 100, "payments": 100},
        ]
        with pytest.raises(HTTPException) as error:
            await _execute(
                factory, ids, principal=None,
                request=routes.ExecuteRequest(
                    model_id=str(ids.root_model), protocol="jdbc",
                    raw_query=('SELECT SUM("value"), SUM("other_value"), COUNT(*) '
                               'FROM "phase3orders"'),
                ),
            )
        assert error.value.status_code == 422
        assert "COUNT(*) with measures from separate FactGroups" in str(error.value.detail)


async def test_linked_fact_group_count_distinct_uses_physical_budget_rows():
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(
            factory, schema, operator="add",
            root_rows=[{"r": "EMEA", "v": 100}, {"r": "EMEA", "v": 100}, {"r": "US", "v": 200}],
            other_rows=[{"r": "EMEA", "v": 10}, {"r": "US", "v": 40}],
        )
        await _publish_linked_fact_group(factory, schema, ids, topology="two", duplicate_sales=True)
        response = await _execute(
            factory, ids, principal=None,
            request=routes.ExecuteRequest(
                model_id=str(ids.root_model), protocol="jdbc",
                raw_query=(
                    'SELECT SUM("value") AS "sales", '
                    'COUNT(DISTINCT "budget_value") AS "budget_values" '
                    'FROM "phase3orders"'
                ),
            ),
        )
        assert response.rows == [{"sales": 400, "budget_values": 2}]
        assert response.columns == ["sales", "budget_values"]
        assert response.route_type == "source"


async def test_linked_fact_group_filter_expression_refuses_before_passthrough():
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(
            factory, schema, operator="add",
            root_rows=[{"r": "EMEA", "v": 100}, {"r": "EMEA", "v": 100}, {"r": "US", "v": 200}],
            other_rows=[{"r": "EMEA", "v": 10}, {"r": "US", "v": 40}],
        )
        await _publish_linked_fact_group(factory, schema, ids, topology="two", duplicate_sales=True)
        with pytest.raises(HTTPException) as error:
            await _execute(
                factory, ids, principal=None,
                request=routes.ExecuteRequest(
                    model_id=str(ids.root_model), protocol="jdbc",
                    raw_query=(
                        'SELECT SUM("value") AS "sales", '
                        'SUM("budget_value") FILTER (WHERE "budget_value" > 10) AS "large_budget" '
                        'FROM "phase3orders"'
                    ),
                ),
            )
        assert error.value.status_code == 422
        detail = str(error.value.detail).lower()
        # The binder refuses a measure inside a row-level expression (FILTER) before
    # the exact renderer; either refusal names the cause.
    assert any(token in detail for token in ("unknown column", "complex", "filter", "exact", "row-level expression"))


async def test_linked_fact_group_window_expression_refuses_clearly():
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(
            factory, schema, operator="add",
            root_rows=[{"r": "EMEA", "v": 100}],
            other_rows=[{"r": "EMEA", "v": 60}, {"r": "EMEA", "v": 40}],
        )
        await _publish_linked_fact_group(factory, schema, ids, topology="two")
        with pytest.raises(HTTPException) as error:
            await _execute(
                factory, ids, principal=None,
                request=routes.ExecuteRequest(
                    model_id=str(ids.root_model), protocol="jdbc",
                    raw_query='SELECT SUM("value") OVER () AS "sales", SUM("budget_value") AS "budget" FROM "phase3orders"',
                ),
            )
        assert error.value.status_code == 422
        detail = str(error.value.detail).lower()
        assert any(token in detail for token in ("window", "exact", "complex", "unknown column", "row-level expression"))


async def test_linked_fact_group_explain_and_validate_cover_the_ordinary_callers():
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(
            factory, schema, operator="add",
            root_rows=[{"r": "EMEA", "v": 100}, {"r": "EMEA", "v": 100}],
            other_rows=[{"r": "EMEA", "v": 60}, {"r": "EMEA", "v": 40}],
        )
        await _publish_linked_fact_group(factory, schema, ids, topology="two", duplicate_sales=True)
        request = routes.ExecuteRequest(
            model_id=str(ids.root_model), protocol="jdbc", force_route="raw",
            raw_query='SELECT SUM("value") AS "sales", SUM("budget_value") AS "budget" FROM "phase3orders"',
        )
        async with factory() as db:
            reset_request_pins()
            explained = await routes._handle_explain(request, db, principal=None)
            validated = await routes._handle_validate(request, db, principal=None)
        assert explained.route_type == "source"
        assert explained.rewritten_query
        assert "_fact_population" in explained.rewritten_query
        assert validated.ok is True
        assert not validated.errors


async def test_linked_fact_group_offset_skips_the_leading_grouped_row():
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(
            factory, schema, operator="add",
            root_rows=[{"r": "EMEA", "v": 100}, {"r": "US", "v": 20}],
            other_rows=[{"r": "EMEA", "v": 60}, {"r": "EMEA", "v": 40}, {"r": "US", "v": 5}],
        )
        await _publish_linked_fact_group(factory, schema, ids, topology="two")
        response = await _execute(
            factory, ids, principal=None,
            request=routes.ExecuteRequest(
                model_id=str(ids.root_model), protocol="jdbc",
                raw_query=(
                    'SELECT "region", SUM("value") AS "sales", SUM("budget_value") AS "budget" '
                    'FROM "phase3orders" GROUP BY "region" ORDER BY "region" LIMIT 1 OFFSET 1'
                ),
            ),
        )
        assert response.rows == [{"region": "US", "sales": 20, "budget": 5}]
        assert response.route_type == "source"


async def test_freshness_rule_is_the_same_on_a_cache_hit_and_a_miss():
    """Lane 7: one freshness rule for cache, materializations and source. A
    CURRENT answer is cached; the same question asked AS_OF a point in time is
    still refused (nothing proves that moment and the source is read live), as
    it is on a cache miss; MAX_AGE is answered live with the same numbers."""
    from fastapi import HTTPException

    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add")
        routes._cache.clear()
        plain = routes.ExecuteRequest(
            model_id=str(ids.root_model),
            raw_query='SELECT "value" FROM "phase3orders"',
            protocol="jdbc",
        )
        current = await _execute(factory, ids, principal=None, request=plain)
        again = await _execute(factory, ids, principal=None, request=plain)  # a cache hit
        assert again.cache_status == "cache_hit"
        assert again.rows == current.rows

        as_of = plain.model_copy(update={"requested_freshness": routes.RequestedFreshnessSpec(
            mode="AS_OF", as_of=datetime(2026, 1, 31, tzinfo=timezone.utc),
        )})
        for cold_cache in (False, True):
            if cold_cache:
                routes._cache.clear()
            with pytest.raises(HTTPException) as exc:
                await _execute(factory, ids, principal=None, request=as_of)
            assert exc.value.status_code == 422
            assert exc.value.detail["error_type"] == "freshness_unprovable"

        max_age = plain.model_copy(update={"requested_freshness": routes.RequestedFreshnessSpec(
            mode="MAX_AGE", max_age_seconds=60,
        )})
        fresh = await _execute(factory, ids, principal=None, request=max_age)
        assert fresh.rows == current.rows
        assert fresh.freshness.is_live and fresh.cache_status is None


async def test_result_cache_keeps_bound_subtotals_and_captions_with_their_query():
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(
            factory, schema, operator="add", output_shape="row_aligned",
            root_rows=[{"r": 101, "v": 10}, {"r": 202, "v": 20}],
        )
        key = "sales_region_key"
        caption_id = uuid.uuid4()
        async with factory() as db:
            await db.execute(text(
                f'ALTER TABLE "{schema}".phase3_orders_fact ADD COLUMN region_caption text'
            ))
            await db.execute(text(
                f'UPDATE "{schema}".phase3_orders_fact '
                "SET region_caption = CASE sales_region_key WHEN 101 THEN 'East' ELSE 'West' END"
            ))
            db.add(ModelColumn(
                id=caption_id, model_table_id=ids.root_table,
                column_name="region_caption", data_type="text", is_nullable=True,
            ))
            db.add(HierarchyLevelAttribute(
                level_id=ids.root_region_level, attribute_id=caption_id,
                attribute_source="physical_column", role="display",
            ))
            await db.flush()
            version = await db.get(ModelVersion, ids.root_version)
            version.snapshot_json = await snapshot_model(ids.root_model, db)
            await db.commit()
        invalidate(ids.root_model)

        request = routes.ExecuteRequest(
            model_id=str(ids.root_model), protocol="jdbc", force_route="source",
            raw_query=f"SELECT {key}, value AS total FROM phase3orders GROUP BY {key}",
        )
        plain = await _execute(factory, ids, principal=None, request=request)
        assert plain.columns == [key, "total"]
        assert {row[key]: row["total"] for row in plain.rows} == {101: 10, 202: 20}

        subtotal = request.model_copy(update={"grouping_sets": [[key], []]})
        grouped = await _execute(factory, ids, principal=None, request=subtotal)
        marker = routes.grouping_marker_name(key)
        assert {(row[key], row["total"], row[marker]) for row in grouped.rows} == {
            (101, 10, 0), (202, 20, 0), (None, 30, 1),
        }

        captioned = request.model_copy(update={"caption_dimensions": [key]})
        with_captions = await _execute(factory, ids, principal=None, request=captioned)
        caption = f"{key}__caption"
        assert with_captions.caption_columns == {key: caption}
        assert {(row[key], row[caption], row["total"]) for row in with_captions.rows} == {
            (101, "East", 10), (202, "West", 20),
        }

        for variant, expected in ((request, plain), (subtotal, grouped), (captioned, with_captions)):
            cached = await _execute(factory, ids, principal=None, request=variant)
            assert cached.cache_status == "cache_hit"
            assert cached.rows == expected.rows and cached.columns == expected.columns
            assert cached.caption_columns == expected.caption_columns


@pytest.mark.parametrize("predicate", [
    "CAST(region AS DATE) > 'today'",
    "age(CAST(region AS DATE)) < INTERVAL '0 days'",
])
async def test_date_relative_filters_reexecute_on_postgres(predicate):
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", root_rows=[
            {"r": "2000-01-01", "v": 40}, {"r": "2099-01-01", "v": 10},
        ])
        request = routes.ExecuteRequest(
            model_id=str(ids.root_model), protocol="jdbc", force_route="source",
            raw_query=f"SELECT SUM(value) AS total FROM phase3orders WHERE {predicate}",
        )
        for _ in range(2):
            answer = await _execute(factory, ids, principal=None, request=request)
            assert answer.rows == [{"total": 10}]
            assert answer.cache_status is None


async def test_result_cache_bypasses_relative_date_casts_across_source_midnight(monkeypatch):
    from shared.cache.result_cache import ResultCache

    cache = ResultCache()
    monkeypatch.setattr(qr_query_cache, "_cache", cache)
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", root_rows=[{"r": "today", "v": 40}])

        async def source_day(zone):
            async with factory() as db:
                connection = await db.get(ProjectConnection, ids.connection)
                connection.config = {**connection.config, "time_zone": zone}
                await db.execute(text(f"SET LOCAL TIME ZONE '{zone}'"))
                today = await db.scalar(text("SELECT CURRENT_DATE"))
                await db.commit()
                return today

        # The two source sessions are 26 hours apart, so they always straddle
        # a calendar boundary without waiting for the wall clock.
        before = await source_day("Etc/GMT+12")
        async with factory() as db:
            await db.execute(text(
                f'ALTER TABLE "{schema}".phase3_orders_fact ADD COLUMN order_date timestamp'
            ))
            await db.execute(
                text(f'UPDATE "{schema}".phase3_orders_fact SET order_date = :midnight'),
                {"midnight": datetime.combine(before, datetime.min.time())},
            )
            column_id = uuid.uuid4()
            db.add(ModelColumn(
                id=column_id, model_table_id=ids.root_table, column_name="order_date",
                data_type="timestamp",
            ))
            await db.flush()
            db.add(Dimension(
                id=uuid.uuid4(), model_id=ids.root_model, name="order_date", source_column_id=column_id,
            ))
            await db.flush()
            (await db.get(ModelVersion, ids.root_version)).snapshot_json = await snapshot_model(ids.root_model, db)
            await db.commit()

        def request(predicate):
            return routes.ExecuteRequest(
                model_id=str(ids.root_model), protocol="jdbc", force_route="source",
                raw_query=f"SELECT value AS total FROM phase3orders WHERE {predicate}",
            )

        relative = [
            request(f"CAST(region AS DATE) = DATE '{before}'"),
            request(f"CAST('to' || 'day' AS DATE) = DATE '{before}'"),
            request("order_date = 'today 00:00:00'"),
        ]
        fixed = request(f"order_date = CAST('{before}' AS DATE)")
        for query in relative:
            answer = await _execute(factory, ids, principal=None, request=query)
            assert answer.rows == [{"total": 40}]
            assert answer.cache_status is None

        assert (await _execute(factory, ids, principal=None, request=fixed)).rows == [{"total": 40}]

        after = await source_day("Pacific/Kiritimati")
        assert after > before
        for query in relative:
            answer = await _execute(factory, ids, principal=None, request=query)
            assert answer.rows == []
            assert answer.cache_status is None

        cached = await _execute(factory, ids, principal=None, request=fixed)
        assert cached.rows == [{"total": 40}]
        assert cached.cache_status == "cache_hit"
        assert len(cache) == 1


@pytest.mark.parametrize("signature, expression, offset", [
    pytest.param("business_date()", "business_date()", 0, id="unqualified"),
    pytest.param("business_date(integer)", '"{schema}".business_date(2)', 2, id="qualified"),
    pytest.param(
        "make_date(integer, integer, integer)", '"{schema}".make_date(2025, 1, 1)', 0,
        id="qualified_builtin_name",
    ),
    pytest.param(
        "make_date(bigint, integer, integer)", "make_date(CAST(2025 AS BIGINT), 1, 1)", 0,
        id="unqualified_builtin_overload",
    ),
    pytest.param(
        "lower(bigint)", "LOWER(CAST(2025 AS BIGINT))", 0, id="recognised_builtin_overload",
    ),
    pytest.param("ltrim(bigint)", "LTRIM(CAST(2025 AS BIGINT))", 0, id="ordinary_trim_routine"),
])
async def test_source_specific_functions_run_live_across_source_midnight(
    monkeypatch, signature, expression, offset,
):
    from unittest.mock import Mock

    from shared.cache.result_cache import ResultCache
    from shared.config import bootstrap
    from shared.semantic.standard_sql_functions import SETTING_KEY
    from src.routing import named_query_resolver as resolver

    read_setting = bootstrap.system_snapshot_get
    monkeypatch.setattr(
        bootstrap, "system_snapshot_get",
        lambda key: signature.startswith(("make_date", "lower")) if key == SETTING_KEY else read_setting(key),
    )
    cache = ResultCache()
    cache_read = Mock(wraps=cache.get)
    cache_write = Mock(wraps=cache.set)
    monkeypatch.setattr(cache, "get", cache_read)
    monkeypatch.setattr(cache, "set", cache_write)
    monkeypatch.setattr(qr_query_cache, "_cache", cache)

    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", root_rows=[{"r": "A", "v": 40}])
        async with factory() as db:
            await db.execute(text(
                f"CREATE FUNCTION {signature} RETURNS date LANGUAGE sql STABLE "
                f"AS $$ SELECT CURRENT_DATE + {offset} $$"
            ))
            await db.commit()

        model_id = str(ids.root_model)

        def request(expression):
            return routes.ExecuteRequest(
                model_id=model_id, protocol="jdbc",
                raw_query=f"SELECT CAST({expression} AS TEXT) AS report_date FROM phase3orders",
            )

        relative = request(expression.format(schema=schema))
        fixed = request("COALESCE(NULL, '2025-01-01'::TEXT)")
        source_days = []
        # These source session zones are 26 hours apart.
        for zone in ("Etc/GMT+12", "Pacific/Kiritimati"):
            async with factory() as db:
                connection = await db.get(ProjectConnection, ids.connection)
                connection.config = {**connection.config, "time_zone": zone}
                await db.execute(text(f"SET LOCAL TIME ZONE '{zone}'"))
                source_day = await db.scalar(text("SELECT CURRENT_DATE"))
                source_days.append(source_day)
                await db.commit()
            answer = await _execute(factory, ids, principal=None, request=relative)
            assert answer.rows == [{"report_date": (source_day + timedelta(days=offset)).isoformat()}]
            assert answer.cache_status is None
            control = await _execute(factory, ids, principal=None, request=fixed)
            assert control.rows == [{"report_date": "2025-01-01"}]
        assert source_days[1] > source_days[0]
        assert control.cache_status == "cache_hit"
        assert cache_read.call_count == 2
        assert cache_write.call_count == 1

        definitions = {
            f"@{name}": resolver.NamedQueryDefinition(str(uuid.uuid4()), name, query.raw_query)
            for name, query in (("relative", relative), ("fixed", fixed))
        }
        monkeypatch.setattr(resolver, "load_named_queries", AsyncMock(return_value=definitions))
        monkeypatch.setattr(
            resolver, "_materialised_named_query_ids",
            AsyncMock(side_effect=lambda _db, candidates: set(candidates)),
        )
        async with factory() as db:
            assert await resolver.matching_named_query(model_id, db, relative.raw_query) is None
            assert await resolver.matching_named_query(model_id, db, fixed.raw_query) == "@fixed"


async def test_rewritten_measure_aggregates_check_resolved_source_routine_across_midnight(
    monkeypatch,
):
    """Bound measure aggregates check the resolved source routine for reuse."""
    from unittest.mock import Mock

    from shared.cache.result_cache import ResultCache
    from src.routing import named_query_resolver as resolver

    cache = ResultCache()
    cache_read = Mock(wraps=cache.get)
    cache_write = Mock(wraps=cache.set)
    monkeypatch.setattr(cache, "get", cache_read)
    monkeypatch.setattr(cache, "set", cache_write)
    monkeypatch.setattr(qr_query_cache, "_cache", cache)

    async with _isolated_catalog() as (factory, schema), AsyncExitStack() as cleanup:
        async def remove_count_overload():
            async with factory.begin() as db:
                await db.execute(text(f'DROP AGGREGATE IF EXISTS "{schema}".count(bigint)'))
                await db.execute(text(f'DROP FUNCTION IF EXISTS "{schema}".count_final(bigint)'))
                await db.execute(text(f'DROP FUNCTION IF EXISTS "{schema}".count_step(bigint, bigint)'))

        cleanup.push_async_callback(remove_count_overload)
        ids = await _seed(factory, schema, operator="add", root_rows=[{"r": "A", "v": 40}])
        await _add_monthly_comparisons(
            factory, schema, ids, "packed", [(2026, 1)],
            key_encoding="year_month_integer", default_agg="avg",
        )
        order_key_col_id = uuid.uuid4()
        order_count_id = uuid.uuid4()
        double_count_id = uuid.uuid4()
        async with factory() as db:
            await db.execute(text(
                f'ALTER TABLE "{schema}".phase3_orders_fact ALTER COLUMN value TYPE bigint, '
                'ALTER COLUMN region TYPE varchar'
            ))
            (await db.get(ModelColumn, ids.root_value)).data_type = "bigint"
            (await db.get(ModelColumn, ids.root_region)).data_type = "varchar"
            (await db.get(Measure, ids.root_measure)).default_agg = "sum"
            await db.execute(text(
                f'ALTER TABLE "{schema}".phase3_orders_fact ADD COLUMN order_key bigint'
            ))
            await db.execute(text(
                f"""UPDATE "{schema}".phase3_orders_fact SET order_key = 1001, region = 'A', value = 40"""
            ))
            await db.execute(text(
                "CREATE FUNCTION count_step(state bigint, val bigint) RETURNS bigint "
                "LANGUAGE sql IMMUTABLE "
                "AS $$ SELECT COALESCE(state, 0) + CASE WHEN val IS NULL THEN 0 ELSE 1 END $$"
            ))
            await db.execute(text(
                "CREATE FUNCTION count_final(state bigint) RETURNS bigint "
                "LANGUAGE sql STABLE "
                "AS $$ SELECT COALESCE(state, 0) + (CURRENT_DATE - DATE '2000-01-01') $$"
            ))
            await db.execute(text(
                "CREATE AGGREGATE count(bigint) ("
                "SFUNC = count_step, STYPE = bigint, FINALFUNC = count_final, INITCOND = '0'"
                ")"
            ))
            db.add(ModelColumn(
                id=order_key_col_id, model_table_id=ids.root_table,
                column_name="order_key", data_type="bigint", is_nullable=False,
            ))
            await db.flush()
            db.add_all([
                Measure(
                    id=order_count_id, model_id=ids.root_model, name="order_count",
                    source_column_id=order_key_col_id, measure_type="standard",
                    data_type="bigint", default_agg="count",
                ),
                Measure(
                    id=double_count_id, model_id=ids.root_model, name="double_order_count",
                    measure_type="calculated", data_type="bigint", default_agg="sum",
                    expression='measure("order_count") * 2',
                    calc_agg_mode="expression_as_written",
                ),
            ])
            await db.flush()
            version = await db.get(ModelVersion, ids.root_version)
            version.snapshot_json = await snapshot_model(ids.root_model, db)
            await db.commit()
        invalidate(ids.root_model)

        model_id = str(ids.root_model)
        bare_count_sql = "SELECT region, order_count FROM phase3orders GROUP BY region"
        calc_count_sql = "SELECT double_order_count FROM phase3orders"
        ytd_avg_sql = "SELECT ytd_value FROM phase3orders WHERE year = 2026 AND period = 202601"
        bare_sum_sql = "SELECT region, value FROM phase3orders GROUP BY region"
        # PostgreSQL compares varchar as text and a whole number with 10.5 as numeric.
        explicit_sum_sql = (
            "SELECT region, SUM(value) AS total FROM phase3orders "
            "WHERE region <> 'GB' AND value > 10.5 GROUP BY region"
        )

        definitions = {
            f"@{name}": resolver.NamedQueryDefinition(
                str(uuid.uuid4()), name, sql, shape="aggregated",
            )
            for name, sql in (
                ("bare_count", bare_count_sql),
                ("calc_count", calc_count_sql),
                ("ytd_avg", ytd_avg_sql),
                ("bare_sum", bare_sum_sql),
                ("explicit_sum", explicit_sum_sql),
            )
        }
        monkeypatch.setattr(resolver, "load_named_queries", AsyncMock(return_value=definitions))
        artifact_lookup = AsyncMock(side_effect=lambda _db, candidates: set(candidates))
        monkeypatch.setattr(resolver, "_materialised_named_query_ids", artifact_lookup)
        monkeypatch.setattr(qr_named_query_execution, "_handle_named_query_reference", AsyncMock(
            side_effect=AssertionError("An unproven aggregate matched a Named Query"),
        ))

        bare_count_req = routes.ExecuteRequest(
            model_id=model_id, protocol="jdbc", raw_query=bare_count_sql,
        )
        calc_count_req = routes.ExecuteRequest(
            model_id=model_id, protocol="jdbc", raw_query=calc_count_sql,
        )
        ytd_avg_req = routes.ExecuteRequest(
            model_id=model_id, protocol="jdbc", force_route="source", raw_query=ytd_avg_sql,
        )
        bare_sum_req = routes.ExecuteRequest(
            model_id=model_id, protocol="jdbc", force_route="source", raw_query=bare_sum_sql,
        )
        explicit_sum_req = routes.ExecuteRequest(
            model_id=model_id, protocol="jdbc", force_route="source", raw_query=explicit_sum_sql,
        )

        source_days = []
        for zone in ("Etc/GMT+12", "Pacific/Kiritimati"):
            async with factory() as db:
                connection = await db.get(ProjectConnection, ids.connection)
                connection.config = {**connection.config, "time_zone": zone}
                await db.execute(text(f"SET LOCAL TIME ZONE '{zone}'"))
                source_day = await db.scalar(text("SELECT CURRENT_DATE"))
                source_days.append(source_day)
                await db.commit()

            expected_count = 1 + (source_day - date(2000, 1, 1)).days
            bare_answer = await _execute(factory, ids, principal=None, request=bare_count_req)
            assert bare_answer.rows == [{"region": "A", "order_count": expected_count}]
            assert bare_answer.cache_status is None

            calc_answer = await _execute(factory, ids, principal=None, request=calc_count_req)
            assert calc_answer.rows == [{"double_order_count": expected_count * 2}]
            assert calc_answer.cache_status is None

            ytd_answer = await _execute(factory, ids, principal=None, request=ytd_avg_req)
            assert ytd_answer.rows == [{"ytd_value": pytest.approx(Decimal(40) / expected_count)}]
            assert ytd_answer.cache_status is None

            bare_sum_answer = await _execute(factory, ids, principal=None, request=bare_sum_req)
            assert bare_sum_answer.rows == [{"region": "A", "value": Decimal("40")}]
            explicit_sum_answer = await _execute(factory, ids, principal=None, request=explicit_sum_req)
            assert explicit_sum_answer.rows == [{"region": "A", "total": Decimal("40")}]

        assert source_days[1] > source_days[0]
        assert bare_sum_answer.cache_status == "cache_hit"
        assert explicit_sum_answer.cache_status == "cache_hit"
        # Only the two proven repeatable built-in queries read and write the cache.
        assert cache_read.call_count == 4
        assert cache_write.call_count == 2
        assert len(cache) == 2

        async with factory() as db:
            assert await resolver.matching_named_query(model_id, db, bare_count_sql) is None
            assert await resolver.matching_named_query(model_id, db, calc_count_sql) is None
            assert await resolver.matching_named_query(model_id, db, ytd_avg_sql) is None
            artifact_lookup.assert_not_awaited()
            assert await resolver.matching_named_query(model_id, db, bare_sum_sql) == "@bare_sum"
            assert await resolver.matching_named_query(model_id, db, explicit_sum_sql) == "@explicit_sum"


@pytest.mark.parametrize("relative,sign,offset,conversion,boolean_amounts", [
    *[
        pytest.param(
            f"SELECT {expression} AS amount FROM phase3orders", sign, offset, conversion, None, id=name,
        )
        for name, expression, sign, offset, conversion in (
            ("implicit", "ABS(region)", 1, 0, "integer"),
            ("explicit", "ABS(CAST(region AS integer))", 1, 0, "integer"),
            ("nested", "ABS(CAST((region::integer) AS bigint))", 1, 0, "integer"),
            ("standalone", "CAST(region AS integer)", 1, 0, "integer"),
            ("operator-left", "region + 1", 1, 1, "integer"),
            ("operator-right", "1 + region", 1, 1, "integer"),
            ("operator-prefix", "-region", -1, 0, "integer"),
            ("operator-overload", "region + 1", 1, 1, "overload"),
        )
    ],
    *[
        pytest.param(sql, None, None, "boolean", amounts, id=name)
        for name, sql, amounts in (
            ("case", "SELECT CASE WHEN region THEN 1 ELSE 0 END AS amount FROM phase3orders", (0, 1)),
            (
                "case-later-branch",
                "SELECT CASE WHEN FALSE THEN 2 WHEN (COALESCE(region, NULL)) THEN 1 ELSE 0 END "
                "AS amount FROM phase3orders",
                (0, 1),
            ),
            ("where", "SELECT 1 AS amount FROM phase3orders WHERE region", (None, 1)),
            (
                "having",
                "SELECT COUNT(*) AS amount FROM phase3orders GROUP BY region HAVING region",
                (None, 1),
            ),
        )
    ],
    *[
        pytest.param(
            f"SELECT {expression} AS amount FROM phase3orders", 1, 0, "money", None, id=name,
        )
        for name, expression in (
            ("coalesce", "COALESCE(region, 1)"),
            ("coalesce-reversed", "COALESCE(NULL::integer, region)"),
            ("case-then", "CASE WHEN TRUE THEN region ELSE 1 END"),
            ("case-else", "CASE WHEN FALSE THEN 1 ELSE region END"),
            ("greatest", "GREATEST(region, 1)"),
            ("least", "LEAST(1000000, region)"),
        )
    ],
    pytest.param(
        "SELECT ARRAY[region, 1] AS amount FROM phase3orders", 1, 0, "money-array", None, id="array",
    ),
    pytest.param(
        "SELECT region::money AS amount FROM phase3orders "
        "UNION ALL SELECT 1 FROM phase3orders WHERE FALSE",
        1, 0, "money", None, id="union",
    ),
])
async def test_source_routine_with_cast_runs_live_across_midnight(
    monkeypatch, relative, sign, offset, conversion, boolean_amounts,
):
    """Guard fresh values and reuse across source dates (Bug-16631, Bug-16645, Bug-16655, Bug-16657)."""
    from unittest.mock import Mock

    from shared.cache.result_cache import ResultCache
    from src.routing import named_query_resolver as resolver

    cache = ResultCache()
    cache_read = Mock(wraps=cache.get)
    cache_write = Mock(wraps=cache.set)
    monkeypatch.setattr(cache, "get", cache_read)
    monkeypatch.setattr(cache, "set", cache_write)
    monkeypatch.setattr(qr_query_cache, "_cache", cache)

    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", root_rows=[{"r": "40", "v": 40}])
        model_id = str(ids.root_model)
        uses_money = conversion in {"money", "money-array"}
        exact = "SELECT CAST(39 AS bigint) + 1 AS amount FROM phase3orders WHERE region <> 'GB'"
        if conversion == "boolean":
            exact = "SELECT CASE WHEN region <> 'GB' THEN 40 ELSE 0 END AS amount FROM phase3orders"
        elif uses_money:
            exact = "SELECT COALESCE(CASE WHEN FALSE THEN 0 ELSE NULL END, 40) AS amount FROM phase3orders"
        definitions = {
            f"@{name}": resolver.NamedQueryDefinition(str(uuid.uuid4()), name, sql)
            for name, sql in (("relative", relative), ("exact", exact))
        }
        monkeypatch.setattr(resolver, "load_named_queries", AsyncMock(return_value=definitions))
        artifact_lookup = AsyncMock(side_effect=lambda _db, candidates: set(candidates))
        monkeypatch.setattr(resolver, "_materialised_named_query_ids", artifact_lookup)

        cast_source = "money" if uses_money else "text"
        cast_target = "boolean" if conversion == "boolean" else "integer"
        async with factory() as db:
            if uses_money:
                await db.execute(text(
                    "ALTER TABLE phase3_orders_fact ALTER COLUMN region TYPE money USING region::numeric::money"
                ))
                (await db.get(ModelColumn, ids.root_region)).data_type = "money"
                (await db.get(ModelVersion, ids.root_version)).snapshot_json = await snapshot_model(ids.root_model, db)
            if conversion == "boolean":
                await db.execute(text(
                    "CREATE FUNCTION daily_boolean(value text) RETURNS boolean LANGUAGE sql STABLE "
                    "AS $$ SELECT value IS NOT NULL AND "
                    "CURRENT_DATE > (CURRENT_TIMESTAMP AT TIME ZONE 'Etc/GMT+12')::date $$"
                ))
            else:
                await db.execute(text(
                    f"CREATE FUNCTION daily_integer(value {cast_source}) RETURNS integer LANGUAGE sql STABLE "
                    "AS $$ SELECT value::numeric::integer + (CURRENT_DATE - DATE '2000-01-01') $$"
                ))
            await db.execute(text(
                f"CREATE CAST ({cast_source} AS {cast_target}) "
                f"WITH FUNCTION daily_{cast_target}({cast_source}) AS IMPLICIT"
            ))
            if conversion == "overload":
                await db.execute(text(
                    "CREATE FUNCTION daily_plus(value text, amount integer) RETURNS integer LANGUAGE sql STABLE "
                    "AS $$ SELECT daily_integer(value) + amount $$"
                ))
                await db.execute(text(
                    "CREATE OPERATOR + (LEFTARG = text, RIGHTARG = integer, FUNCTION = daily_plus)"
                ))
            await db.commit()
        if uses_money:
            invalidate(ids.root_model)

        try:
            source_days = []
            answers = []
            for zone in ("Etc/GMT+12", "Pacific/Kiritimati"):
                async with factory() as db:
                    connection = await db.get(ProjectConnection, ids.connection)
                    connection.config = {**connection.config, "time_zone": zone}
                    await db.execute(text(f"SET LOCAL TIME ZONE '{zone}'"))
                    source_day = await db.scalar(text("SELECT CURRENT_DATE"))
                    source_days.append(source_day)
                    await db.commit()

                answer = await _execute(factory, ids, principal=None, request=routes.ExecuteRequest(
                    model_id=model_id, protocol="jdbc", force_route="source", raw_query=relative,
                ))
                answers.append(answer)
                control = await _execute(factory, ids, principal=None, request=routes.ExecuteRequest(
                    model_id=model_id, protocol="jdbc", raw_query=exact, force_route="source",
                ))
                assert control.rows == [{"amount": 40}]

            assert source_days[1] > source_days[0]
            amounts = boolean_amounts if conversion == "boolean" else [
                sign * (40 + (day - date(2000, 1, 1)).days) + offset for day in source_days
            ]
            if conversion == "money-array":
                amounts = [[amount, 1] for amount in amounts]
            assert [answer.rows for answer in answers] == [
                [] if amount is None else [{"amount": amount}] for amount in amounts
            ]
            assert all(answer.cache_status is None for answer in answers)
            assert control.cache_status == "cache_hit"
            assert cache_read.call_count == 2
            assert cache_write.call_count == 1
            async with factory() as db:
                assert await resolver.matching_named_query(model_id, db, relative) is None
                artifact_lookup.assert_not_awaited()
                assert await resolver.matching_named_query(model_id, db, exact) == "@exact"
        finally:
            async with factory() as db:
                if conversion == "overload":
                    await db.execute(text("DROP OPERATOR + (text, integer)"))
                    await db.execute(text("DROP FUNCTION daily_plus(text, integer)"))
                await db.execute(text(f"DROP CAST ({cast_source} AS {cast_target})"))
                await db.execute(text(f"DROP FUNCTION daily_{cast_target}({cast_source})"))
                await db.commit()


_FIXED_OFFSET_PROJECTION = (
    "SELECT region, CAST(COALESCE(TIMETZ '12:00:00-05', NULL) AS TEXT) "
    "AS local_time FROM phase3orders"
)


@pytest.mark.parametrize("statement, fixed_statement", [
    *[
        pytest.param(f"SELECT CAST({expression} AS TEXT) AS local_time FROM phase3orders", None, id=name)
        for name, expression in (
            ("cast", "CAST(TIME '12:00:00' AS TIMETZ)"),
            ("implicit_comparison", "TIMETZ '12:00:00-05' = '12:00:00'"),
            ("typed_comparison", "TIMETZ '12:00:00-05' = TIME '12:00:00'"),
            (
                "computed_comparison",
                "COALESCE(TIMETZ '12:00:00-05', NULL) = COALESCE(TIME '12:00:00', NULL)",
            ),
            ("array_concat", "ARRAY[TIME '12:00:00'] || ARRAY[TIMETZ '12:00:00-05']"),
            ("array_cat", "ARRAY_CAT(ARRAY[TIME '12:00:00'], ARRAY[TIMETZ '12:00:00-05'])"),
        )
    ],
    *[
        pytest.param(
            f"SELECT region, CAST({expression} AS TEXT) AS local_time FROM phase3orders",
            _FIXED_OFFSET_PROJECTION,
            id=name,
        )
        for name, expression in (
            ("lag_value", "LAG(TIME '12:00:00', 0, TIMETZ '12:00:00-05') OVER (ORDER BY region)"),
            ("lead_default", "LEAD(TIMETZ '12:00:00-05', 1, TIME '12:00:00') OVER (ORDER BY region)"),
            ("width_bucket", "WIDTH_BUCKET(TIME '12:00:00', ARRAY[TIMETZ '12:00:00-05'])"),
            ("array_contains", """ARRAY[TIMETZ '12:00:00-05'] @> '{"12:00:00"}'"""),
            ("array_overlap", """ARRAY[TIMETZ '12:00:00-05'] && '{"12:00:00"}'"""),
            (
                "time_period_overlap",
                "(TIME '12:00:00', TIME '12:15:00') OVERLAPS (TIMETZ '12:00:00-05', TIMETZ '12:15:00-05')",
            ),
            ("source_function", "EXTRACT(EPOCH FROM timestamptz(DATE '2025-03-08', TIME '12:00:00'))"),
        )
    ],
    pytest.param(
        "SELECT region FROM phase3orders "
        "WHERE (TIMETZ '12:00:00-05' AT TIME ZONE INTERVAL '-05:00') = ',12:00:00'",
        None,
        id="computed_timetz_delimited_input",
    ),
    pytest.param(
        "SELECT region FROM phase3orders WHERE order_time_with_zone = ',12:00:00'",
        "SELECT region FROM phase3orders WHERE region = ',12:00:00'",
        id="physical_timetz_delimited_input",
    ),
    pytest.param(
        "SELECT TIME '12:00:00' AS local_time FROM phase3orders "
        "UNION ALL SELECT TIMETZ '12:00:00-05' FROM phase3orders",
        None,
        id="union_all",
    ),
    pytest.param(
        "SELECT TIME '12:00:00' AS local_time FROM phase3orders "
        "INTERSECT SELECT TIMETZ '12:00:00-05' AS other_time FROM phase3orders",
        None,
        id="intersect",
    ),
    pytest.param(
        "(SELECT NULL AS local_time FROM phase3orders UNION ALL SELECT TIME '12:00:00' FROM phase3orders) "
        "EXCEPT SELECT TIMETZ '12:00:00-05' FROM phase3orders",
        None,
        id="nested_except",
    ),
    pytest.param(
        "SELECT local_time FROM (SELECT TIME '12:00:00' AS local_time FROM phase3orders) AS times "
        "UNION ALL SELECT TIMETZ '12:00:00-05' FROM phase3orders",
        None,
        id="derived_time",
    ),
    pytest.param(
        "SELECT p.region, v.local_time FROM phase3orders p "
        "CROSS JOIN (VALUES (TIME '12:00:00'), (TIMETZ '12:00:00-05')) AS v(local_time)",
        None,
        id="values",
    ),
    pytest.param(
        "SELECT p.region, v.local_time FROM phase3orders p "
        "CROSS JOIN (VALUES ('T12:00:00'), (TIMETZ '12:00:00-05')) AS v(local_time)",
        None,
        id="untyped_values",
    ),
    pytest.param(
        "SELECT p.region, v.local_time FROM phase3orders p "
        "CROSS JOIN (VALUES (TIMETZ '12:00:00-05')) AS v(local_time) "
        "WHERE v.local_time = 'T12:00:00'",
        None,
        id="derived_timetz_comparison",
    ),
    pytest.param(
        "SELECT p.region, v.local_time FROM phase3orders p "
        "CROSS JOIN (VALUES (TIMETZ '12:00:00-05')) AS v(local_time) "
        "WHERE v.local_time IN ('12:00:00,')",
        None,
        id="derived_timetz_delimited_input",
    ),
    pytest.param(
        "SELECT p.region, v.local_time FROM phase3orders p "
        "CROSS JOIN (VALUES (TIMETZ '12:00:00-05')) AS v(local_time) "
        "WHERE COALESCE(v.local_time, NULL) = '12:00:00,'",
        None,
        id="computed_derived_timetz_comparison",
    ),
    pytest.param(
        "SELECT p.region, CASE WHEN v.local_time IS NULL THEN ',12:00:00' "
        "ELSE v.local_time END AS local_time FROM phase3orders p "
        "CROSS JOIN (VALUES (CAST(NULL AS TIMETZ))) AS v(local_time)",
        None,
        id="derived_timetz_case",
    ),
    pytest.param(
        "SELECT p.region, v.local_time FROM phase3orders p "
        "CROSS JOIN (VALUES ('12:00:00-05'), (TIMETZ '12:00:00-05')) AS v(local_time) "
        "WHERE COALESCE(v.local_time, NULL) = ',12:00:00'",
        None,
        id="derived_timetz_values_common_type",
    ),
    pytest.param(
        "SELECT p.region, v.local_time FROM phase3orders p "
        "CROSS JOIN (SELECT '12:00:00-05' AS local_time "
        "UNION ALL SELECT TIMETZ '12:00:00-05') AS v "
        "WHERE COALESCE(v.local_time, NULL) = ',12:00:00'",
        None,
        id="derived_timetz_set_common_type",
    ),
    pytest.param(
        "SELECT p.region FROM phase3orders p "
        "CROSS JOIN (VALUES (ARRAY[TIMETZ '12:00:00-05'])) AS v(local_times) "
        "WHERE v.local_times = '{\"12:00:00\"}'",
        None,
        id="derived_timetz_array_comparison",
    ),
    pytest.param(
        "SELECT p.region FROM phase3orders p "
        "CROSS JOIN (VALUES (ARRAY[TIMETZ '12:00:00-05'])) AS v(local_times) "
        "WHERE array_positions(v.local_times, ',12:00:00') = ARRAY[1]",
        None,
        id="derived_timetz_array_positions",
    ),
    pytest.param(
        "SELECT p.region, times.local_time FROM phase3orders p CROSS JOIN "
        "(SELECT v.local_time FROM (VALUES (1, NULL), (2, TIME '12:00:00'), "
        "(3, TIMETZ '12:00:00-05')) AS v(position, local_time)) AS times",
        None,
        id="nested_values",
    ),
    *[
        pytest.param(
            "SELECT p.region, b.local_time FROM phase3orders p "
            "CROSS JOIN (VALUES (TIME '12:00:00')) AS a(local_time) "
            f"{join} (VALUES (TIMETZ '12:00:00-05')) AS b(local_time){using}",
            None,
            id=name,
        )
        for name, join, using in (
            ("join_using", "JOIN", " USING (local_time)"),
            ("natural_join", "NATURAL JOIN", ""),
        )
    ],
])
async def test_result_cache_bypasses_session_offset_when_casting_time(monkeypatch, statement, fixed_statement):
    from collections import Counter
    from unittest.mock import Mock

    from fastapi.encoders import jsonable_encoder

    from shared.cache.result_cache import ResultCache
    from src.routing import named_query_resolver as resolver

    physical_time = "order_time_with_zone" in statement
    automatic_route = fixed_statement is not None
    if "array_positions(" in statement or "timestamptz(" in statement:
        from shared.config import bootstrap
        from shared.semantic.standard_sql_functions import SETTING_KEY

        read_setting = bootstrap.system_snapshot_get
        monkeypatch.setattr(
            bootstrap, "system_snapshot_get",
            lambda key: False if key == SETTING_KEY else read_setting(key),
        )

    cache = ResultCache()
    monkeypatch.setattr(qr_query_cache, "_cache", cache)
    cache_read = Mock(wraps=cache.get)
    cache_write = Mock(wraps=cache.set)
    monkeypatch.setattr(cache, "get", cache_read)
    monkeypatch.setattr(cache, "set", cache_write)
    region = ",12:00:00" if physical_time else "A"
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", root_rows=[{"r": region, "v": 40}])
        if physical_time:
            async with factory() as db:
                await db.execute(text(
                    "ALTER TABLE phase3_orders_fact ADD COLUMN order_time_with_zone timetz "
                    "DEFAULT TIMETZ '12:00:00-05'"
                ))
                column_id = uuid.uuid4()
                db.add(ModelColumn(
                    id=column_id, model_table_id=ids.root_table, column_name="order_time_with_zone",
                    data_type="time with time zone",
                ))
                await db.flush()
                db.add(Dimension(
                    model_id=ids.root_model, name="order_time_with_zone", source_column_id=column_id,
                ))
                await db.flush()
                (await db.get(ModelVersion, ids.root_version)).snapshot_json = await snapshot_model(ids.root_model, db)
                await db.commit()
        if automatic_route:
            named_query_id = uuid.uuid4()
            definition = resolver.NamedQueryDefinition(str(named_query_id), "orders_at_noon", statement)
            definitions = {"@orders_at_noon": definition}
            monkeypatch.setattr(resolver, "load_named_queries", AsyncMock(return_value=definitions))
            artifact_lookup = AsyncMock(side_effect=lambda _db, candidates: set(candidates))
            monkeypatch.setattr(resolver, "_materialised_named_query_ids", artifact_lookup)
            monkeypatch.setattr(qr_named_query_execution, "_handle_named_query_reference", AsyncMock(
                side_effect=AssertionError("The clock-dependent query matched a Named Query"),
            ))

        async def choose_zone_and_read_source(zone):
            async with factory() as db:
                connection = await db.get(ProjectConnection, ids.connection)
                connection.config = {**connection.config, "time_zone": zone}
                await db.execute(text(f"SET LOCAL TIME ZONE '{zone}'"))
                # Parse untyped literals separately under each session offset.
                rows = (await db.execute(text(
                    f"/* {zone} */ WITH phase3orders AS (SELECT * FROM phase3_orders_fact) {statement}"
                ))).mappings().all()
                await db.commit()
                return result_rows(rows)

        def request(statement):
            return routes.ExecuteRequest(
                model_id=str(ids.root_model), protocol="jdbc", force_route=None if automatic_route else "source",
                raw_query=statement,
            )

        def result_rows(rows):
            return Counter(tuple(sorted(jsonable_encoder(dict(row)).items())) for row in rows)

        relative = request(statement)
        fixed = request(fixed_statement or (
            "(SELECT NULL AS local_time, TIME '08:00:00' AS opening_time FROM phase3orders "
            "UNION ALL SELECT TIMETZ '2025-03-08 12:00:00 America/New_York', TIME '08:00:00' FROM phase3orders) "
            "UNION ALL SELECT '12:00:00-05', TIME '08:00:00' FROM phase3orders "
            "CROSS JOIN (VALUES (TIME '08:00:00', TIMETZ '12:00:00-05'), "
            "(TIME '09:00:00', NULL)) AS v(opening_time, fixed_time) "
            "WHERE COALESCE(v.fixed_time, NULL) = 'T12:00:00 -05,' OR v.fixed_time IS NULL"
        ))

        expected_before = await choose_zone_and_read_source("Etc/GMT+5")
        before = await _execute(factory, ids, principal=None, request=relative)
        live_routes = {"raw", "source"} if automatic_route else {"source"}
        assert before.route_type in live_routes
        assert result_rows(before.rows) == expected_before
        control = await _execute(factory, ids, principal=None, request=fixed)
        if physical_time:
            assert control.rows == [{"region": region}]
        elif fixed_statement is not None:
            assert control.rows == [{"region": region, "local_time": "12:00:00-05"}]
        else:
            assert Counter(jsonable_encoder(row["local_time"]) for row in control.rows) == {
                None: 1, "12:00:00-05:00": 3,
            }

        expected_after = await choose_zone_and_read_source("Etc/GMT+4")
        assert expected_after != expected_before
        after = await _execute(factory, ids, principal=None, request=relative)
        assert after.route_type in live_routes
        assert result_rows(after.rows) == expected_after
        assert before.cache_status is None
        assert after.cache_status is None
        cached = await _execute(factory, ids, principal=None, request=fixed)
        assert cached.rows == control.rows
        assert cached.cache_status == "cache_hit"
        # Only the fixed query performs a lookup on both calls and writes on its miss.
        assert cache_read.call_count == 2
        assert cache_write.call_count == 1
        assert len(cache) == 1
        if automatic_route:
            assert await resolver.matching_named_query(str(ids.root_model), None, statement) is None
            artifact_lookup.assert_not_awaited()
        if fixed_statement == _FIXED_OFFSET_PROJECTION:
            definitions["@fixed"] = resolver.NamedQueryDefinition(str(uuid.uuid4()), "fixed", fixed_statement)
            async with factory() as db:
                assert await resolver.matching_named_query(str(ids.root_model), db, fixed_statement) == "@fixed"


async def test_result_cache_bypasses_named_zone_conversion_of_time_with_offset(monkeypatch):
    from shared.cache.result_cache import ResultCache

    cache = ResultCache()
    monkeypatch.setattr(qr_query_cache, "_cache", cache)
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", root_rows=[{"r": "A", "v": 40}])
        expression = "CAST(TIMETZ '12:00:00-05' AT TIME ZONE 'America/New_York' AS TEXT)"
        request = routes.ExecuteRequest(
            model_id=str(ids.root_model), protocol="jdbc", force_route="source",
            raw_query=f"SELECT region, {expression} AS local_time FROM phase3orders",
        )
        for _ in range(2):
            async with factory() as db:
                expected = await db.scalar(text(f"SELECT {expression}"))
            answer = await _execute(factory, ids, principal=None, request=request)
            assert answer.rows == [{"region": "A", "local_time": expected}]
            assert answer.cache_status is None
        assert len(cache) == 0


@pytest.mark.parametrize("aggregation,expected", [("SUM", {"region": "A", "total": 100}),
                                                  ("AVG", {"region": "B", "total": 60})])
async def test_selected_measure_sort_uses_its_aliased_requested_value_on_both_routes(aggregation, expected):
    """Bug-11277: selected AVG sorts its output, not its SUM default/grain name."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", root_rows=[
            {"r": "A", "v": 100}, {"r": "A", "v": 0}, {"r": "B", "v": 60},
        ])
        await _seed_sales_aggregate(
            factory, schema, ids, grain=("region",), measure_name="value", statistics=("sum", "count"),
        )
        await _measure_connection(factory, ids)
        request = routes.ExecuteRequest(
            model_id=str(ids.root_model), protocol="jdbc",
            raw_query=f'SELECT region, {aggregation}(value) AS total FROM phase3orders '
                      'GROUP BY region ORDER BY value DESC LIMIT 1',
        )
        source = await _execute(factory, ids, principal=None, request=request.model_copy(update={"force_route": "source"}))
        routes._cache.clear()
        automatic = await _execute(factory, ids, principal=None, request=request)
        assert source.route_type == "source" and automatic.route_type == "aggregate"
        assert source.rows == automatic.rows == [expected]


@pytest.mark.real_population_resolvers
async def test_narrow_pocket_refresh_reads_changed_source_while_broad_pocket_stays_eligible(monkeypatch):
    """Bug-11290: exercise the shared refresh, actual router and PostgreSQL target."""
    import httpx
    from shared.pocket import refresh as refresh_owner

    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", other_rows=[
            {"r": "UK", "v": Decimal("100")}, {"r": "US", "v": Decimal("5")},
        ])
        target_id, broad_id, narrow_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        async with factory() as db:
            db.add(Persona(
                model_id=ids.other_model, name="Technical", slug="technical",
                is_builtin_technical=True, includes_hidden_columns=True, bypass_row_security=True,
            ))
            db.add(DataTarget(id=target_id, model_id=ids.other_model, project_connection_id=ids.connection,
                              target_type="postgresql", display_name="pocket target", config={"schema": schema}))
            await db.flush()
            model = await db.get(Model, ids.other_model)
            model.target_id = target_id
            db.add_all([
                PocketDefinition(id=broad_id, model_id=ids.other_model, target_id=target_id,
                                 physical_table_name="refresh_broad", target_schema=schema,
                                 # Bug-11087: the broad pocket's governing WHERE contains the narrow one.
                                 defining_sql="SELECT * FROM phase3payments WHERE region IN ('UK', 'US')",
                                 query_fingerprint="refresh-broad",
                                 predicate_set_hash="all", status="stale"),
                PocketDefinition(id=narrow_id, model_id=ids.other_model, target_id=target_id,
                                 physical_table_name="refresh_narrow", target_schema=schema,
                                 defining_sql="SELECT * FROM phase3payments WHERE region = 'UK'", query_fingerprint="refresh-narrow",
                                 predicate_set_hash="uk", status="stale"),
            ])
            db.add(PocketPredicate(pocket_definition_id=broad_id, column_name="region", operator="in", value_json={"value": ["UK", "US"]}))
            db.add(PocketPredicate(pocket_definition_id=narrow_id, column_name="region", operator="eq", value_json={"value": "UK"}))
            await db.flush()
            version = await db.get(ModelVersion, ids.other_version)
            version.snapshot_json = await snapshot_model(ids.other_model, db)
            await db.commit()
        invalidate(ids.other_model)

        requested_routes = []

        async def refresh_setting(key, **_kwargs):
            # This fixture has catalog/source/runtime schemas, not the system
            # settings database. Keep the actual row-admission guard active
            # with a configured ceiling above this three-row witness.
            assert key == "pocket.max_rows"
            return 1000

        monkeypatch.setattr(refresh_owner, "get_setting", refresh_setting)
        from src.routing import pocket_matcher

        async def pocket_setting(key, **_kwargs):
            assert key == "pocket.model_enabled"
            return True

        monkeypatch.setattr(pocket_matcher, "get_setting", pocket_setting)
        snapshot_get = pocket_matcher.system_snapshot_get
        monkeypatch.setattr(pocket_matcher, "system_snapshot_get", lambda key: {
            "pocket.enabled": True,
        }.get(key, snapshot_get(key)))

        async def router_http(request):
            import jwt

            from shared.auth.middleware import _build_user_from_payload
            from shared.config.settings import get_settings

            body = json.loads(request.content)
            query = routes.ExecuteRequest(**body)
            authorization = request.headers.get("authorization", "")
            assert authorization.startswith("Bearer ")
            settings = get_settings()
            service = _build_user_from_payload(jwt.decode(
                authorization.removeprefix("Bearer "), settings.JWT_SECRET_KEY,
                algorithms=[settings.JWT_ALGORITHM], audience="service",
            ))
            async with factory() as db:
                reset_request_pins()
                if request.url.path.endswith("/explain"):
                    requested_routes.append(body.get("force_route"))
                    creator, persona = await routes.pocket_refresh_subject(
                        db, service, body["model_id"],
                    )
                    reply = await routes._handle_explain(
                        query, db, principal=Principal.from_current_user(creator),
                        persona_id=str(persona.id), persona=persona,
                        current_user=service,
                    )
                else:
                    assert request.url.path.endswith("/validate")
                    reply = await routes._handle_validate(query, db, principal=None)
            return httpx.Response(200, json=reply.model_dump(mode="json"))

        original_client = httpx.AsyncClient
        monkeypatch.setattr(refresh_owner.httpx, "AsyncClient", lambda **kwargs: original_client(
            **kwargs, transport=httpx.MockTransport(router_http),
        ))
        for pocket_id in (broad_id, narrow_id):
            async with factory() as db:
                run = await refresh_owner.refresh_pocket_definition(
                    pocket_id, db, tenant_id=_TENANT, refresh_mode="full", triggered_by="test",
                )
                assert run.status == "completed", run.error_message
                pocket = await db.get(PocketDefinition, pocket_id)
                assert pocket.population_predicates == {"proven": True, "predicates": []}
            if pocket_id == broad_id:
                async with factory() as db:
                    await db.execute(text(f'INSERT INTO "{schema}".phase3_payments_fact(region,value) VALUES (\'UK\',50)'))
                    await db.commit()
                async with factory() as db:
                    reset_request_pins()
                    automatic = await routes._handle_explain(routes.ExecuteRequest(
                        model_id=str(ids.other_model), protocol="jdbc",
                        raw_query="SELECT * FROM phase3payments WHERE region = 'UK'",
                    ), db, principal=None)
                    assert automatic.route_type == "pocket", (automatic.reason, automatic.trace.model_dump(mode="json"))
        async with factory() as db:
            broad = await db.get(PocketDefinition, broad_id)
            narrow = await db.get(PocketDefinition, narrow_id)
            broad_table = quoted_artifact_table(broad.target_schema, broad.physical_table_name)
            narrow_table = quoted_artifact_table(narrow.target_schema, narrow.physical_table_name)
            stale = (await db.execute(text(f"SELECT SUM(value) FROM {broad_table} WHERE region='UK'"))).scalar_one()
            fresh = (await db.execute(text(f"SELECT SUM(value) FROM {narrow_table}"))).scalar_one()
            source_total = (await db.execute(text(f'SELECT SUM(value) FROM "{schema}".phase3_payments_fact WHERE region=\'UK\''))).scalar_one()
            assert (stale, fresh) == (Decimal("100"), Decimal("150"))
            assert fresh == source_total
            assert narrow.status == "fresh" and narrow.row_count == 2 and narrow.last_refresh_at is not None
        assert requested_routes == ["source", "source"]


@pytest.mark.parametrize("mapped", [False, True])
async def test_unwindowed_composition_sorts_completed_outputs_with_and_without_reuse(mapped):
    """Bug-11291: direct output expressions are sorted over the completed relation."""
    async with _isolated_catalog() as (factory, schema):
        values = {101: Decimal("10"), 202: Decimal("0"), 303: Decimal("-10"), 404: None}
        ids = await _seed(factory, schema, operator="add", output_shape="row_aligned",
                          root_rows=[{"r": region, "v": value} for region, value in values.items()],
                          other_rows=[{"r": region, "v": 0} for region in values])
        principal = None
        if mapped:
            mapping_table = uuid.uuid4()
            async with factory() as db:
                await db.execute(text(f'CREATE TABLE "{schema}".phase3_user_region_map(user_id text, region integer)'))
                await db.execute(text(f'INSERT INTO "{schema}".phase3_user_region_map(user_id,region) VALUES (:u,:r)'),
                                 [{"u": _USER, "r": region} for region in values])
                db.add(ModelTable(id=mapping_table, model_id=ids.root_model, source_id=ids.root_source,
                                  table_type="dim_detail", physical_name=f"{schema}.phase3_user_region_map",
                                  alias="user_region_map", display_name="User region map"))
                role_rule = await db.get(RowSecurityRule, ids.root_rule)
                role_rule.is_enabled = False
                db.add(RowSecurityRule(model_id=ids.root_model, name="Mapped region keys",
                                       dimension_path="sales_region_key", rule_type="user_mapping",
                                       mapping_table_id=mapping_table, mapping_user_column="user_id",
                                       mapping_value_column="region", is_enabled=True))
                await db.flush()
                version = await db.get(ModelVersion, ids.root_version)
                version.snapshot_json = await snapshot_model(ids.root_model, db)
                await db.commit()
            invalidate(ids.root_model)
            principal = _ADMIN_PRINCIPAL
        request = _reuse_request(ids)
        request.raw_query += ' ORDER BY COALESCE(combined_value,0) DESC, shared_region'
        first = await _execute(factory, ids, principal=principal, request=request)
        routes._cache.clear()
        again = await _execute(factory, ids, principal=principal, request=request)
        expected = [{"shared_region": region, "combined_value": values[region]} for region in [101, 202, 404, 303]]
        assert first.rows == again.rows == expected
        assert first.columns == again.columns == ["shared_region", "combined_value"]
        routes._cache.clear()
        clipped = await _execute(factory, ids, principal=principal,
                                 request=request.model_copy(update={"row_limit": 2}))
        assert clipped.rows == expected[:2]
        assert clipped.rows_returned == 2 and clipped.truncated and clipped.row_limit == 2


async def test_measure_sort_with_different_selected_values_declines_acceleration():
    """Bug-11277: several requested values cannot pick an arbitrary projection."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", root_rows=[
            {"r": "A", "v": 100}, {"r": "A", "v": 0}, {"r": "B", "v": 60},
        ])
        await _seed_sales_aggregate(
            factory, schema, ids, grain=("region",), measure_name="value", statistics=("sum", "count"),
        )
        request = routes.ExecuteRequest(
            model_id=str(ids.root_model), protocol="jdbc",
            raw_query='SELECT region, SUM(value) AS total, AVG(value) AS average FROM phase3orders '
                      'GROUP BY region ORDER BY value DESC LIMIT 1',
        )
        source = await _execute(factory, ids, principal=None, request=request.model_copy(update={"force_route": "source"}))
        routes._cache.clear()
        automatic = await _execute(factory, ids, principal=None, request=request)
        assert automatic.route_type == "source"
        assert automatic.rows == source.rows


async def test_nonadjacent_private_group_requeries_its_governed_population():
    """Bug-11299: discovery coordinates and totals share the declared parent.

    This cross-service guard uses the gateway's installed parser and adapter,
    plus the real router/RLS/source execution. XMLA wire identity is covered
    in the gateway's existing session-cube home.
    """
    import src
    from sqlglot import exp
    from shared.connector_qualify import quote_identifier

    # Both services call their package `src`; extend its search path only to
    # load the real gateway `dax` package alongside the current router owner.
    gateway_src = Path(__file__).resolve().parents[3] / "gateway" / "src"
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(src, "__path__", [*src.__path__, str(gateway_src)])
        from src.dax.cube_model import build_cube_dimensions
        from src.dax.session_cube_query import SessionCubeQuery
        from src.dax.session_cubes import bind_definition
        from src.dax.ts_mdx_parser import parse_session_cube_statement

    statement = '''CREATE SESSION CUBE [Nested groups] FROM [phase3orders]
      (MEASURE [phase3orders].[value] AS [Amount],
       DIMENSION [phase3orders].[Dimensions].[region] HIDDEN AS _XL_GROUPING77,
       DIMENSION [Dimensions].[region] NOT_RELATED_TO_FACTS FROM _XL_GROUPING77
         (LEVEL [(All)], LEVEL [Region1] GROUPING, LEVEL [Channel1] GROUPING,
          LEVEL [Region3] GROUPING, LEVEL [region],
          GROUP [Region1].[North]
            (GROUP [Region3].[Major branches]
               (MEMBER [Dimensions].[region].&[EMEA])),
          GROUP [Channel1].[Retail]
            (MEMBER [Dimensions].[region].&[EMEA],
             MEMBER [Dimensions].[region].&[APAC])))'''
    dimensions = [{"id": "region", "name": "region", "data_type": "TEXT"}]
    measures = [{"id": "value", "name": "value", "default_agg": "sum"}]
    parsed = parse_session_cube_statement(statement)
    assert parsed is not None
    view = bind_definition(parsed, measures, build_cube_dimensions(dimensions, []))

    def member_predicate(paths):
        return exp.or_(*[
            exp.and_(*[
                exp.EQ(this=exp.column(name, quoted=True), expression=exp.convert(value))
                for name, value in path
            ]) for path in paths
        ]).sql(dialect="postgres")

    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", root_rows=[
            {"r": "EMEA", "v": 10}, {"r": "EMEA", "v": 20}, {"r": "APAC", "v": 1000},
        ])
        principal = _ADMIN_PRINCIPAL
        routes_seen = []

        async def governed_execute(*, sql, **kwargs):
            result = await _execute(factory, ids, principal=principal, request=routes.ExecuteRequest(
                model_id=str(ids.root_model), protocol="jdbc", raw_query=sql,
                force_route="source", grouping_sets=kwargs.get("grouping_sets"),
            ))
            routes_seen.append(result.route_type)
            return result.model_dump()

        adapter = SessionCubeQuery(
            view, dimensions, [], model_slug="phase3orders", query_budget=16,
            member_limit=100, member_predicate=member_predicate, other_caption="Other",
        )
        members = await adapter.member_data(governed_execute, {}, {})
        child, = members["[Dimensions].[region]"]["members_by_level"]["2"]
        assert child["name"] == "Major branches"
        assert child["key_path"] == ["North", "Retail", "Major branches"]
        assert "APAC" not in json.dumps(members)
        column = adapter.groupings["region"]["level_columns"][2]
        child_identifier = quote_identifier("postgres", column)
        result = await adapter.execute(
            governed_execute,
            sql=f'SELECT {child_identifier}, SUM("Amount") AS total FROM phase3orders GROUP BY {child_identifier}',
        )
        async with factory() as db:
            oracle = (await db.execute(text(
                f'SELECT SUM(value) FROM "{schema}".phase3_orders_fact WHERE region = :region'
            ), {"region": "EMEA"})).scalar_one()
        assert oracle == 30
        assert result["rows"] == [{"total": oracle, column: "Major branches"}]
        assert routes_seen and set(routes_seen) == {"source"}


async def test_sql_fraction_filters_keep_exact_source_values_and_member_validation():
    """Bug-10774: actual SQL decimals fall back intact; typed members stay strict."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", root_rows=[
            {"r": "EMEA", "v": value}
            for value in (-2, 1, 2, 3, 9007199254740993, 9007199254740994, None)
        ])
        async with factory() as db:
            await db.execute(text(f'ALTER TABLE "{schema}".phase3_orders_fact ADD COLUMN score_band bigint'))
            await db.execute(text(f'UPDATE "{schema}".phase3_orders_fact SET score_band=value'))
            column = ModelColumn(
                id=uuid.uuid4(), model_table_id=ids.root_table,
                column_name="score_band", data_type="BIGINT",
            )
            db.add(column)
            await db.flush()
            db.add(Dimension(
                model_id=ids.root_model, name="score_band", source_column_id=column.id,
            ))
            await db.flush()
            version = await db.get(ModelVersion, ids.root_version)
            version.snapshot_json = await snapshot_model(ids.root_model, db)
            await db.commit()
        invalidate(ids.root_model)
        await _seed_sales_aggregate(
            factory, schema, ids, grain=("score_band",), measure_name="value",
            statistics=("sum", "count", "min", "max"),
        )
        for predicate in (
            "score_band=1 OR score_band=1.25",
            "score_band > -1.5 OR score_band IS NULL",
            "score_band IN (1,1.25,NULL) OR score_band IS NULL",
            "score_band < 9007199254740993.5 OR score_band IS NULL",
        ):
            async with factory() as db:
                oracle = [dict(row) for row in (await db.execute(text(
                    f'SELECT score_band,SUM(value) AS total FROM "{schema}".phase3_orders_fact '
                    f'WHERE {predicate} GROUP BY score_band ORDER BY score_band'
                ))).mappings().all()]
            result = await _execute(factory, ids, principal=None, request=routes.ExecuteRequest(
                model_id=str(ids.root_model), protocol="jdbc",
                raw_query=f'SELECT score_band,SUM(value) AS total FROM phase3orders '
                f'WHERE {predicate} GROUP BY score_band ORDER BY score_band',
            ))
            assert result.route_type == "source"
            assert result.rows == oracle, (predicate, result.rows, oracle)


async def test_plugin_preserves_large_members_and_calculated_dates():
    """Bug-16026 and Bug-16073: distinct IDs and declared dates survive the wire."""
    from shared.db.models import UserDefinedAttribute, UserDefinedAttributeColumnRef
    from src.api import plugin

    first_key = 2**53
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", root_rows=[
            {"r": "2026-01-01", "v": first_key},
            {"r": "2026-01-02", "v": first_key + 1},
            {"r": "2026-01-03", "v": -(first_key + 1)},
            {"r": "2026-01-04", "v": first_key - 1},
            {"r": "2026-01-05", "v": None},
        ])
        async with factory() as db:
            (await db.get(RowSecurityRule, ids.root_rule)).is_enabled = False
            await db.execute(text(
                f'ALTER TABLE "{schema}".phase3_orders_fact ALTER COLUMN value TYPE bigint'
            ))
            (await db.get(ModelColumn, ids.root_value)).data_type = "bigint"
            attribute = UserDefinedAttribute(
                id=uuid.uuid4(), model_id=ids.root_model, table_id=ids.root_table,
                name="posting_day", expression="CAST(region AS DATE)",
                output_data_type="date", validated=True,
            )
            db.add(attribute)
            await db.flush()
            db.add_all([
                UserDefinedAttributeColumnRef(attribute_id=attribute.id, column_id=ids.root_region),
                Dimension(model_id=ids.root_model, name="posting_day", is_time_dim=True,
                          user_defined_attribute_id=attribute.id),
                Dimension(model_id=ids.root_model, name="member_key", source_column_id=ids.root_value),
            ])
            await db.flush()
            (await db.get(ModelVersion, ids.root_version)).snapshot_json = await snapshot_model(ids.root_model, db)
            await db.commit()
        invalidate(ids.root_model)

        async def tenant_db(_tenant_id):
            async with factory() as db:
                reset_request_pins()
                yield db

        request = plugin.PluginExecuteRequest(
            project_id=str(ids.project), model_id=str(ids.root_model), measures=["value"],
            dimensions=["posting_day", "member_key"], order_by=[{"field": "posting_day"}],
        )
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(plugin, "get_tenant_db", tenant_db)
            patch.setattr(plugin, "check_rate_limit", AsyncMock(return_value=100))
            result = await plugin.plugin_execute(request, Response(), _structured_user())

        wire = result.model_dump(mode="json")
        annotation = wire["annotation"]
        assert annotation["dimensions"]["posting_day"]["type"] == "date"
        assert annotation["timeDimensions"]["posting_day"] == annotation["dimensions"]["posting_day"]
        assert annotation["dimensions"]["member_key"]["type"] == "bigint"
        assert wire["data"] == [
            {"posting_day": "2026-01-01", "member_key": str(first_key), "value": first_key},
            {"posting_day": "2026-01-02", "member_key": str(first_key + 1), "value": first_key + 1},
            {"posting_day": "2026-01-03", "member_key": str(-(first_key + 1)), "value": -(first_key + 1)},
            {"posting_day": "2026-01-04", "member_key": first_key - 1, "value": first_key - 1},
            {"posting_day": "2026-01-05", "member_key": None, "value": None},
        ]


@pytest.mark.parametrize("aggregation,input_type,operands,operator,expected", [
    ("avg", "INTEGER", [3.25], "gt", {"EMEA": Decimal("3.5")}),
    ("sum", "INTEGER", [3.25], "gt", {"EMEA": 7}),
    ("min", "INTEGER", [0.5], "gt", {"APAC": 1, "EMEA": 3}),
    ("max", "INTEGER", [9.75], "lt", {"APAC": 1, "EMEA": 4}),
    ("count", "TEXT", [1.5], "gt", {"EMEA": 2}),
    ("count_distinct", "TEXT", [1.5], "gt", {"EMEA": 2}),
    ("sum", "INTEGER", [1, 7], "in", {"APAC": 1, "EMEA": 7}),
])
async def test_numeric_grouped_plugin_filter_matches_source_and_aggregate(
    aggregation, input_type, operands, operator, expected,
):
    """Bug-11278 / MW-DR-03: numeric aggregates accept fractional thresholds while
    an integer dimension retains its whole-number filter validation.
    """
    from src.api import plugin

    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", root_rows=[
            {"r": "EMEA", "v": 3}, {"r": "EMEA", "v": 4}, {"r": "APAC", "v": 1},
        ])
        async with factory() as db:
            (await db.get(RowSecurityRule, ids.root_rule)).is_enabled = False
            await db.execute(text(
                f'ALTER TABLE "{schema}".phase3_orders_fact '
                f'ALTER COLUMN value TYPE {input_type} USING value::{input_type}'
            ))
            column = await db.get(ModelColumn, ids.root_value)
            column.data_type = input_type
            db.add(Dimension(
                id=uuid.uuid4(), model_id=ids.root_model, name="score_band",
                source_column_id=ids.root_value, is_time_dim=False,
            ))
            measure = await db.get(Measure, ids.root_measure)
            measure.default_agg = aggregation
            measure.data_type = "numeric" if aggregation == "avg" else "integer"
            await db.flush()
            version = await db.get(ModelVersion, ids.root_version)
            version.snapshot_json = await snapshot_model(ids.root_model, db)
            await db.commit()
        invalidate(ids.root_model)

        async def tenant_db(_tenant_id):
            async with factory() as db:
                reset_request_pins()
                yield db

        request = plugin.PluginExecuteRequest(
            project_id=str(ids.project), model_id=str(ids.root_model),
            measures=["value"], dimensions=["region"],
            measure_filters=[{"measure_id": str(ids.root_measure), "operator": operator,
                              "values": operands, "effective_aggregation": "sum"}],
        )
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(plugin, "get_tenant_db", tenant_db)
            patch.setattr(plugin, "check_rate_limit", AsyncMock(return_value=100))
            source = await plugin.plugin_execute(request, Response(), _structured_user())
            assert source.route.route_type == "source"
            assert {row["region"]: row["value"] for row in source.data} == expected
            assert source.query["measure_filters"][0]["values"] == operands
            await _seed_sales_aggregate(
                factory, schema, ids, grain=("region",), measure_name="value",
                statistics=("sum", "count") if aggregation == "avg" else (aggregation,),
            )
            # Constitution 4.17: an average answers from the aggregate only on a
            # measured connection whose roll-up equals its AVG.
            await _measure_connection(factory, ids)
            accelerated = await plugin.plugin_execute(request, Response(), _structured_user())
            assert accelerated.route.route_type == "aggregate"
            assert {row["region"]: row["value"] for row in accelerated.data} == expected
            assert accelerated.query["measure_filters"] == source.query["measure_filters"]
            if input_type == "INTEGER":
                integer_filter = request.model_copy(update={
                    "filters": [plugin.PluginFilter(dimension="score_band", operator="eq", values=[1.25])],
                })
                with pytest.raises(HTTPException) as refused:
                    await plugin.plugin_execute(integer_filter, Response(), _structured_user())
                assert refused.value.status_code == 422
                assert "Fractional value" in str(refused.value.detail)


async def _fail_admitted_aggregate(factory, decision, failure):
    """Change real persisted serving state only after its matcher admitted it."""
    assert decision.admitted_generation is not None
    async with factory() as db:
        artifact = await db.get(AggregateDefinition, uuid.UUID(decision.aggregate_id))
        if failure == "missing_relation":
            await db.execute(text(f'DROP TABLE "{artifact.target_schema}"."{artifact.physical_table_name}"'))
        else:
            run_id = uuid.uuid4()
            db.add(AggregateRefreshRun(
                id=run_id, aggregate_definition_id=artifact.id, refresh_mode="full",
                status="completed", completed_at=datetime.now(timezone.utc),
            ))
            await db.flush()
            artifact.active_refresh_run_id = run_id
            artifact.proven_as_of_watermark = None
        await db.commit()


@pytest.mark.parametrize("mode", ["AS_OF", "CURRENT", "MAX_AGE"])
@pytest.mark.parametrize("failure", ["generation_change", "missing_relation"])
async def test_artifact_recovery_preserves_the_original_freshness_request(mode, failure, monkeypatch):
    from shared.saved_result_as_of import apply_proven_as_of_watermark, read_proven_as_of_watermark

    as_of = datetime(2026, 9, 30, tzinfo=timezone.utc)
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", root_rows=[{"r": "UK", "v": 100}])
        aggregate_id = await _seed_sales_aggregate(factory, schema, ids, grain=("region",), measure_name="value")
        async with factory() as db:
            aggregate = await db.get(AggregateDefinition, aggregate_id)
            proof = apply_proven_as_of_watermark(aggregate, as_of)
            await db.execute(text(f'UPDATE "{schema}".phase3_orders_fact SET value=150'))
            current = (await db.execute(text(f'SELECT SUM(value) FROM "{schema}".phase3_orders_fact'))).scalar_one()
            await db.commit()
        invalidate_aggregate_inventory(ids.root_model)
        historical_request = routes.ExecuteRequest(
            model_id=str(ids.root_model), protocol="jdbc", raw_query='SELECT SUM(value) AS total FROM phase3orders',
            requested_freshness=routes.RequestedFreshnessSpec(mode="AS_OF", as_of=as_of),
        )
        historical = await _execute(factory, ids, principal=None, request=historical_request)
        assert historical.route_type == "aggregate" and historical.aggregate_id == str(aggregate_id)
        assert historical.rows == [{"total": 100}] and current == 150

        real_execute = routes.execute_routed_query
        admitted, executed = [], []
        rewrite = AsyncMock(wraps=routes.rewrite_for_source)
        connection_read = AsyncMock(wraps=routes.execute_on_connection)

        async def fail_once(bound, decision, db):
            executed.append(decision.route_type)
            if decision.route_type == "aggregate" and not admitted:
                artifact = await db.get(AggregateDefinition, uuid.UUID(decision.aggregate_id))
                assert read_proven_as_of_watermark(artifact) == proof
                assert decision.admitted_generation is not None
                admitted.append(decision)
                await _fail_admitted_aggregate(factory, decision, failure)
            return await real_execute(bound, decision, db)

        monkeypatch.setattr(qr_routed_execution, "execute_routed_query", fail_once)
        monkeypatch.setattr(qr_query_rewriter, "rewrite_for_source", rewrite)
        monkeypatch.setattr('src.execution.dispatcher.execute_on_connection', connection_read)
        routes._cache.clear()
        freshness = routes.RequestedFreshnessSpec(
            mode=mode, as_of=as_of if mode == "AS_OF" else None,
            max_age_seconds=60 if mode == "MAX_AGE" else None,
        )
        request = historical_request.model_copy(update={"requested_freshness": freshness})
        if mode == "AS_OF":
            with pytest.raises(HTTPException) as refused:
                unexpected = await _execute(factory, ids, principal=None, request=request)
                pytest.fail(f"Historical recovery delivered live rows {unexpected.rows} via {unexpected.route_type}")
            assert refused.value.status_code == 422
            assert refused.value.detail["error_type"] == "freshness_unprovable"
            assert executed == ["aggregate"]
            rewrite.assert_not_awaited()
            assert connection_read.await_count == (1 if failure == "missing_relation" else 0)
        else:
            recovered = await _execute(factory, ids, principal=None, request=request)
            assert recovered.route_type == "source"
            assert recovered.rows == [{"total": current}]
            assert executed == ["aggregate", "source"]
            rewrite.assert_awaited_once()
        assert len(admitted) == 1


@pytest.mark.parametrize("proof_change", ["replace", "clear"])
async def test_warm_aggregate_inventory_reloads_historical_proof(proof_change, monkeypatch):
    from shared.saved_result_as_of import apply_proven_as_of_watermark

    as_of = datetime(2026, 9, 30, tzinfo=timezone.utc)
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", root_rows=[{"r": "UK", "v": 100}])
        aggregate_id = await _seed_sales_aggregate(factory, schema, ids, grain=("region",), measure_name="value")
        async with factory() as db:
            apply_proven_as_of_watermark(await db.get(AggregateDefinition, aggregate_id), as_of)
            await db.commit()
        invalidate_aggregate_inventory(ids.root_model)
        request = routes.ExecuteRequest(
            model_id=str(ids.root_model), protocol="jdbc", raw_query='SELECT SUM(value) AS total FROM phase3orders',
            requested_freshness=routes.RequestedFreshnessSpec(mode="AS_OF", as_of=as_of),
        )
        for _ in range(2):
            answer = await _execute(factory, ids, principal=None, request=request)
            assert answer.route_type == "aggregate" and answer.rows == [{"total": 100}]
        async with factory() as db:
            apply_proven_as_of_watermark(
                await db.get(AggregateDefinition, aggregate_id),
                as_of + timedelta(days=1) if proof_change == "replace" else None,
            )
            await db.commit()
        execute = AsyncMock(wraps=routes.execute_routed_query)
        monkeypatch.setattr(qr_routed_execution, "execute_routed_query", execute)
        with pytest.raises(HTTPException) as refused:
            await _execute(factory, ids, principal=None, request=request)
        assert refused.value.status_code == 422 and refused.value.detail["error_type"] == "freshness_unprovable"
        execute.assert_not_awaited()
        # Clearing or replacing historical proof does not invalidate a current answer.
        current = await _execute(factory, ids, principal=None, request=request.model_copy(update={
            "requested_freshness": routes.RequestedFreshnessSpec(mode="CURRENT"),
        }))
        assert current.route_type == "aggregate" and current.rows == [{"total": 100}]


async def _add_security_only_region_lookup(factory, schema, ids, collation="__database_default__", key_type="text"):
    table_id, key_id, region_id = [uuid.uuid4() for _ in range(3)]
    async with factory() as db:
        await db.execute(text(f'CREATE TABLE "{schema}".phase3_regions (region_key {key_type} PRIMARY KEY,region text)'))
        await db.execute(text(f'INSERT INTO "{schema}".phase3_regions VALUES (\'EMEA\',\'EMEA\'),(\'APAC\',\'APAC\')'))
        db.add(ModelTable(id=table_id, model_id=ids.root_model, source_id=ids.root_source,
                          table_type="dim_detail", physical_name=f"{schema}.phase3_regions", alias="regions",
                          display_name="Regions"))
        await db.flush()
        # Both text join operands use the database's default collation; schema
        # discovery records it as such; an imported model records it as unknown.
        db.add_all([
            ModelColumn(id=key_id, model_table_id=table_id, column_name="region_key", data_type="text",
                        is_primary_key=True, source_collation=collation),
            ModelColumn(id=region_id, model_table_id=table_id, column_name="region", data_type="text"),
        ])
        (await db.get(ModelColumn, ids.root_region)).source_collation = collation
        await db.flush()
        dimension = await db.get(Dimension, ids.root_dimension)
        dimension.source_column_id = region_id
        db.add(Join(id=uuid.uuid4(), model_id=ids.root_model, left_table_id=ids.root_table,
                    right_table_id=table_id, left_column_id=ids.root_region, right_column_id=key_id,
                    join_type="left", cardinality="many_to_one"))
        db.add(FactGroupTableBinding(fact_group_id=ids.root_group, model_table_id=table_id))
        await db.flush()
        version = await db.get(ModelVersion, ids.root_version)
        version.snapshot_json = await snapshot_model(ids.root_model, db)
        await db.commit()
    invalidate(ids.root_model)
    return key_id


async def _measure_build_join_keys(factory, ids, aggregate_id, build_sql):
    """Record a build generation with the router's own key checks measured on its source rows."""
    from shared.artifact_target_binding import apply_source_build_binding, current_source_build_binding
    from shared.auth.middleware import CurrentServiceUser
    from shared.auth.service_principal import SCOPE_POCKET_REFRESH
    from shared.semantic.build_join_keys import BuildJoinKeys, measured_pairs

    build_user = CurrentServiceUser(
        principal="named-query-refresh", tenant_id=_TENANT, role="system_admin", scopes=[SCOPE_POCKET_REFRESH],
    )
    async with factory() as db:
        reset_request_pins()
        compiled = await routes._handle_explain(routes.ExecuteRequest(
            model_id=str(ids.root_model), protocol="jdbc", raw_query=build_sql,
            force_route="source", canonical_sql=True, include_hidden=True,
        ), db, principal=None, current_user=build_user)
        keys = BuildJoinKeys(compiled.materialization_key_checks or [])
        keys.consume(dict((await db.execute(text(keys.select(compiled.rewritten_query)))).mappings().first()))
        run_id = uuid.uuid4()
        db.add(AggregateRefreshRun(
            id=run_id, aggregate_definition_id=aggregate_id, refresh_mode="full",
            status="completed", completed_at=datetime.now(timezone.utc),
        ))
        await db.flush()
        artifact = await db.get(AggregateDefinition, aggregate_id)
        artifact.active_refresh_run_id = run_id
        # As a full refresh does: the source identity it read, then the keys it measured there.
        source = await current_source_build_binding(db, ids.root_model)
        assert source is not None
        apply_source_build_binding(artifact, source)
        artifact.built_for_source_binding = keys.stamp(artifact.built_for_source_binding, run_id)
        await db.commit()
    invalidate_aggregate_inventory(ids.root_model)
    return measured_pairs(artifact.built_for_source_binding, run_id)


@pytest.mark.parametrize("failure", [
    "generation_change", "missing_relation", "imported", "imported_other_collation", "imported_unreadable",
])
async def test_artifact_recovery_keeps_security_only_join_and_restricted_total(failure, monkeypatch):
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add")
        imported = failure.startswith("imported")
        region_key = await _add_security_only_region_lookup(
            factory, schema, ids, "__unknown__" if imported else "__database_default__",
            'text COLLATE "C"' if failure == "imported_other_collation" else "text",
        )
        rule_reads = []
        read_rules = source_introspection.discover_column_collations

        async def counted_read(*args, **kwargs):
            rule_reads.append(kwargs["table"])
            if failure == "imported_unreadable":
                raise ConnectionError("source catalogue unavailable")
            return await read_rules(*args, **kwargs)

        monkeypatch.setattr(source_introspection, "discover_column_collations", counted_read)
        aggregate_id = await _seed_sales_aggregate(factory, schema, ids, grain=("region",), measure_name="value")
        # Leaving the lookup out is lossless only on a key the build measured unique.
        measured = await _measure_build_join_keys(
            factory, ids, aggregate_id, 'SELECT region, SUM(value) AS "value__sum" FROM phase3orders GROUP BY region',
        )
        # The build asks the source once per table, whatever the model records. A rule that
        # is not the database default, or cannot be read, proves nothing about the join.
        assert sorted(rule_reads) == ["phase3_orders_fact", "phase3_regions"]
        proven = failure not in ("imported_other_collation", "imported_unreadable")
        assert measured == ({(str(region_key), str(ids.root_region))} if proven else set())
        async with factory() as db:
            assert (await db.get(ModelColumn, region_key)).source_collation == (
                "__unknown__" if imported else "__database_default__")
        principal = _ADMIN_PRINCIPAL
        request = routes.ExecuteRequest(model_id=str(ids.root_model), protocol="jdbc",
                                        raw_query='SELECT SUM(value) AS total FROM phase3orders')
        direct = await _execute(factory, ids, principal=principal,
                                request=request.model_copy(update={"force_route": "source"}))
        accelerated = await _execute(factory, ids, principal=principal, request=request)
        async with factory() as db:
            expected = (await db.execute(text(
                f'SELECT SUM(s.value) FROM "{schema}".phase3_orders_fact s '
                f'LEFT JOIN "{schema}".phase3_regions r ON s.region=r.region_key WHERE r.region=\'EMEA\''
            ))).scalar_one()
        assert direct.rows == accelerated.rows == [{"total": expected}] and expected == 12
        if not proven:
            assert accelerated.route_type == "source", accelerated.reason
            return
        assert accelerated.route_type == "aggregate" and accelerated.aggregate_id == str(aggregate_id), accelerated.reason
        if imported:
            return

        real_execute = routes.execute_routed_query
        admitted = []

        async def fail_once(bound, decision, db):
            if decision.route_type == "aggregate" and not admitted:
                compiled = decision.security_compiled
                assert compiled is not None and compiled.security_column_owners
                with pytest.raises(HTTPException) as unsafe:
                    routes._inject_security_where(
                        f'SELECT SUM(value) FROM "{schema}".phase3_orders_fact', compiled,
                    )
                assert unsafe.value.status_code == 403
                assert unsafe.value.detail["reason_code"] == "security_column_owner_not_scanned"
                admitted.append(decision)
                await _fail_admitted_aggregate(factory, decision, failure)
            return await real_execute(bound, decision, db)

        monkeypatch.setattr(qr_routed_execution, "execute_routed_query", fail_once)
        routes._cache.clear()
        recovered = await _execute(factory, ids, principal=principal, request=request)
        assert recovered.route_type == "source" and recovered.rows == direct.rows
        assert recovered.security_rules_applied == [str(ids.root_rule)]
        assert len(admitted) == 1


async def test_a_rule_recorded_on_the_previous_database_does_not_prove_a_join_on_this_one():
    """Bug-19688: the deployed version keeps the rules of the database it was discovered on."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add")
        await _add_security_only_region_lookup(factory, schema, ids)
        async with factory() as db:
            # The database now behind the connection compares the fact column ignoring case.
            await db.execute(text(f'CREATE COLLATION "{schema}".fold '
                                  "(provider = icu, locale = 'und-u-ks-level2', deterministic = false)"))
            await db.execute(text(f'ALTER TABLE "{schema}".phase3_orders_fact ALTER COLUMN region TYPE text COLLATE "{schema}".fold'))
            await db.execute(text(f"INSERT INTO \"{schema}\".phase3_regions VALUES ('emea', 'emea')"))
            await db.commit()
        aggregate_id = await _seed_sales_aggregate(factory, schema, ids, grain=("region",), measure_name="value")
        async with factory() as db:
            stored = (await db.get(AggregateDefinition, aggregate_id)).physical_table_name
            await db.execute(text(f'TRUNCATE "{schema}"."{stored}"'))
            await db.execute(text(
                f'INSERT INTO "{schema}"."{stored}" (region, "value__sum") SELECT r.region, SUM(s.value) '
                f'FROM "{schema}".phase3_orders_fact s LEFT JOIN "{schema}".phase3_regions r ON s.region = r.region_key '
                'GROUP BY r.region'))
            await db.commit()
        measured = await _measure_build_join_keys(
            factory, ids, aggregate_id, 'SELECT region, SUM(value) AS "value__sum" FROM phase3orders GROUP BY region',
        )
        request = routes.ExecuteRequest(model_id=str(ids.root_model), protocol="jdbc",
                                        raw_query='SELECT SUM(value) AS total FROM phase3orders')
        direct = await _execute(factory, ids, principal=None, request=request.model_copy(update={"force_route": "source"}))
        answer = await _execute(factory, ids, principal=None, request=request)
        assert (answer.rows, answer.route_type, measured) == (direct.rows, "source", set())


@pytest.mark.parametrize("relation", ["model", "persona", "adapter", "prefixed", "collision-qualified", "alias-qualified"])
@pytest.mark.parametrize("shape", ["grouped", "detail", "measure", "repeated"])
async def test_jdbc_sql_keeps_aliases_rows_and_declared_relation_context(relation, shape):
    """Bug-11742: serve original client SQL through real binding and execution."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", root_rows=[
            {"r": "UK", "v": 10}, {"r": "UK", "v": 20}, {"r": "US", "v": 5},
        ])
        persona_id = uuid.uuid4()
        async with factory() as db:
            db.add(Persona(id=persona_id, model_id=ids.root_model, name="Business", slug="business"))
            await db.commit()
            if shape == "grouped":
                oracle = await db.execute(text(f'SELECT region AS "Area", SUM(value) AS total '
                    f'FROM "{schema}".phase3_orders_fact GROUP BY region ORDER BY "Area"'))
            elif shape == "detail":
                oracle = await db.execute(text(f'SELECT region AS "Area", value AS total '
                    f'FROM "{schema}".phase3_orders_fact ORDER BY value'))
            elif shape == "measure":
                oracle = await db.execute(text(f'SELECT value AS total '
                    f'FROM "{schema}".phase3_orders_fact ORDER BY value'))
            else:
                oracle = await db.execute(text(f'SELECT region AS "Area", value AS total, region AS "Other Area" '
                    f'FROM "{schema}".phase3_orders_fact ORDER BY value'))
            expected = [dict(row._mapping) for row in oracle]
        table = {"model": "phase3orders", "persona": "phase3orders_business",
                 "adapter": "phase3orders__phase3_orders_fact",
                 "prefixed": "project__phase3orders_2", "collision-qualified": "alpha__sales",
                 "alias-qualified": "phase3orders"}[relation]
        # Bug-11914: clients qualify columns by the advertised relation itself,
        # or by an arbitrary FROM alias that happens to contain '__'.
        qualifier = '"alpha__sales"' if relation in {"collision-qualified", "alias-qualified"} else "s"
        from_relation = f'"{table}"' if relation == "collision-qualified" else f'"{table}" {qualifier}'
        if shape == "grouped":
            sql = f'SELECT {qualifier}.region AS "Area", SUM({qualifier}.value) AS total FROM {from_relation} GROUP BY {qualifier}.region ORDER BY "Area"'
        elif shape == "detail":
            sql = f'SELECT {qualifier}.region AS "Area", {qualifier}.value AS total FROM {from_relation} ORDER BY {qualifier}.value'
        elif shape == "measure":
            sql = f'SELECT {qualifier}.value AS total FROM {from_relation} ORDER BY {qualifier}.value'
        else:
            sql = f'SELECT {qualifier}.region AS "Area", {qualifier}.value AS total, {qualifier}.region AS "Other Area" FROM {from_relation} ORDER BY {qualifier}.value'
        request = routes.ExecuteRequest(model_id=str(ids.root_model), raw_query=sql,
            relation_aliases={table: str(ids.root_model)} if relation in {"prefixed", "collision-qualified"} else {},
            persona_id=str(persona_id) if relation == "persona" else None)
        answer = await _execute(factory, ids, principal=None, request=request)
        assert request.raw_query == sql
        assert answer.rows == expected
        assert answer.columns == list(expected[0])


async def test_jdbc_invalid_grouping_and_unknown_adapter_are_refused_by_the_owner():
    """Bug-11742: SQL meaning and declared relation ownership remain enforced."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add")
        for sql, status_code in [
            ('SELECT region, value, SUM(value) FROM phase3orders', 400),
            ('SELECT SUM(value) FROM phase3orders__fabricated', 422),
        ]:
            with pytest.raises(HTTPException) as denied:
                await _execute(factory, ids, principal=None, request=routes.ExecuteRequest(
                    model_id=str(ids.root_model), raw_query=sql,
                ))
            assert denied.value.status_code == status_code
        with pytest.raises(HTTPException) as denied:
            await _execute(factory, ids, principal=None, request=routes.ExecuteRequest(
                model_id=str(ids.root_model), raw_query='SELECT SUM(value) FROM foreign_context',
                relation_aliases={"foreign_context": str(ids.other_model)},
            ))
        assert denied.value.status_code == 422
        with pytest.raises(HTTPException) as denied:
            await _execute(factory, ids, principal=None, request=routes.ExecuteRequest(
                model_id=str(ids.root_model), raw_query='SELECT SUM(value) FROM phase3orders',
                relation_aliases={"phase3orders": str(ids.other_model)},
            ))
        assert denied.value.status_code == 422
        # A transport mapping does not declare a SQL alias or make a hidden
        # FROM name visible after the caller has assigned another alias.
        for sql in (
            'SELECT "alpha__sales".region FROM phase3orders',
            'SELECT "alpha__sales".region FROM "alpha__sales" AS s',
        ):
            with pytest.raises(HTTPException) as denied:
                await _execute(factory, ids, principal=None, request=routes.ExecuteRequest(
                    model_id=str(ids.root_model), raw_query=sql,
                    relation_aliases={"alpha__sales": str(ids.root_model)},
                ))
            assert denied.value.status_code == 422


@pytest.mark.parametrize("sql", [
    'WITH base AS (SELECT region, value FROM {relation}) '
    'SELECT region, SUM(value) AS total FROM base GROUP BY region ORDER BY region',
    'SELECT s.region, s.value, ROW_NUMBER() OVER (PARTITION BY s.region ORDER BY s.value) AS row_number '
    'FROM {relation} s ORDER BY s.region, s.value',
    'SELECT region, SUM(value) AS total FROM (SELECT region, value FROM {relation}) base '
    'GROUP BY region ORDER BY region',
    'SELECT COUNT(*) AS n FROM {relation} f CROSS JOIN {relation} d',
], ids=["cte", "window", "derived", "literal-cross-join"])
async def test_complex_sql_owner_keeps_postgres_values(sql):
    """Bug-11743: source execution preserves the complete statement's meaning."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", root_rows=[
            {"r": "UK", "v": 10}, {"r": "UK", "v": 20}, {"r": "US", "v": 5},
        ])
        async with factory() as db:
            oracle = await db.execute(text(sql.format(relation=f'"{schema}".phase3_orders_fact')))
            expected = [dict(row._mapping) for row in oracle]
        request = routes.ExecuteRequest(model_id=str(ids.root_model),
            raw_query=sql.format(relation='"phase3orders"'))
        answer = await _execute(factory, ids, principal=None, request=request)
        assert answer.rows == expected
        assert answer.columns == list(expected[0])


async def test_execute_forwards_kpi_parameter_scope_to_its_owner():
    """Bug-11744: the real execute entry cannot drop the request context."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add")
        request = routes.ExecuteRequest(
            model_id=str(ids.root_model), protocol="jdbc",
            raw_query='SELECT * FROM "phase3orders$KPIs"',
            session_vars={"app.region": "EMEA"},
        )
        with pytest.raises(HTTPException) as denied:
            await _execute(factory, ids, principal=None, request=request)
        assert denied.value.status_code == 403
        assert "session-variable context" in denied.value.detail


async def test_execute_serves_scorecard_with_separate_fact_group_policies(monkeypatch):
    """A scorecard without a group choice serves each scoped value (Bug-14068, Bug-17804)."""
    import httpx
    from shared.db.models import KPI, KPILatest

    async with _isolated_catalog() as (factory, schema):
        ids = await _seed_same_model_sales_budget(factory, schema, enable_rls=True)
        persona_id = await _create_same_model_restricted_persona(factory, ids)
        budget_rule_id = uuid.uuid4()
        async with factory() as db:
            await acquire_model_definition_lock(db, ids.root_model)
            (await db.get(RowSecurityRule, ids.root_rule)).applies_to_roles = ["member"]
            db.add(RowSecurityRule(
                id=budget_rule_id, model_id=ids.root_model, name="Budget rows",
                rule_type="role_predicate", dimension_path="budget_region_code",
                predicate_expression="in('budget_region_code', '202')",
                applies_to_roles=["member"], is_enabled=True,
            ))
            kpis = {
                measure: KPI(id=uuid.uuid4(), model_id=ids.root_model, name=measure,
                             kpi_type="simple_measure", expression=f'measure("{measure}")',
                             is_deployed=True)
                for measure in ("actual_sales", "budget")
            }
            db.add_all(kpis.values())
            await db.flush()
            version = await db.get(ModelVersion, ids.root_version)
            version.snapshot_json = await snapshot_model(ids.root_model, db)
            model = await db.get(Model, ids.root_model)
            epoch = model.deploy_epoch
            expected = {}
            for measure, table, dimension, region in (
                ("actual_sales", "phase3_orders_fact", "sales_region_key", 101),
                ("budget", "phase3_payments_fact", "budget_region_code", 202),
            ):
                expected[measure] = await db.scalar(text(
                    f'SELECT SUM(value) FROM "{schema}"."{table}" WHERE "{dimension}" = :region'
                ), {"region": region})
                global_value = await db.scalar(text(f'SELECT SUM(value) FROM "{schema}"."{table}"'))
                assert global_value != expected[measure]
                db.add(KPILatest(
                    model_id=model.id, kpi_id=kpis[measure].id, kpi_name=measure, value=global_value,
                    evaluation_failed=False,
                    evaluated_for_version_id=version.id, evaluated_for_epoch=epoch,
                    evaluated_for_data_epoch=model.data_epoch, eval_started_at=datetime.now(UTC),
                ))
            await db.commit()
        invalidate(ids.root_model)

        user = CurrentUser("phase3-user", _TENANT, _USER, role="member", raw_token="phase3-token")
        app = FastAPI()
        app.include_router(routes.router)
        app.dependency_overrides[get_current_user] = lambda: user
        query = {"model_id": str(ids.root_model), "protocol": "jdbc", "persona_id": str(persona_id)}
        names_by_id = {str(kpi.id): name for name, kpi in kpis.items()}

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://router") as router_client:
            async def kpi_owner(request):
                # Keep the service transport local. Each value still comes
                # from the production binder, row security and source route.
                params = request.url.params
                assert request.headers["authorization"] == f"Bearer {user.raw_token}"
                assert params["deployed_only"] == "true"
                assert params["persona_id"] == str(persona_id)
                assert params["expected_deploy_epoch"] == str(epoch)
                assert "fact_group_id" not in params and "model_fact_group" not in params
                if request.method == "GET":
                    return httpx.Response(200, json=[
                        {"id": kpi_id, "evaluation_valid_after": None} for kpi_id in names_by_id
                    ])
                assert request.url.path.endswith("/kpis/evaluate-batch")
                assert params["expected_deployed_version_id"] == str(ids.root_version)
                results = []
                for kpi_id in json.loads(request.content)["kpi_ids"]:
                    name = names_by_id[kpi_id]
                    evaluated = await router_client.post("/execute", json={
                        **query, "persona_id": params["persona_id"], "client_kind": "kpi",
                        "expected_deployed_version_id": params["expected_deployed_version_id"],
                        "raw_query": f'SELECT SUM("{name}") AS amount FROM "phase3orders"',
                    })
                    assert evaluated.status_code == 200, evaluated.text
                    result = evaluated.json()
                    results.append({
                        "kpi_id": kpi_id, "withheld": False, "evaluation_failed": False,
                        "value_str": str(result["rows"][0]["amount"]),
                        "security_rules_applied": result["security_rules_applied"],
                    })
                return httpx.Response(200, json={"results": results})

            monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: AsyncClient(
                transport=httpx.MockTransport(kpi_owner), **kwargs,
            ))
            scorecard = await router_client.post("/execute", json={
                **query, "raw_query": 'SELECT kpi_name, value FROM "phase3orders$KPIs"',
            })
        assert scorecard.status_code == 200, scorecard.text
        answer = scorecard.json()
        assert len(answer["rows"]) == len(expected)
        assert {row["kpi_name"]: Decimal(str(row["value"])) for row in answer["rows"]} == expected
        assert set(answer["security_rules_applied"]) == {str(ids.root_rule), str(budget_rule_id)}


async def test_single_fact_known_answer_remains_ordinary_real_source_path():
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add")
        response = await _execute(
            factory,
            ids,
            principal=None,
            request=_ordinary_request(ids),
        )

        assert response.rows == [{"value": Decimal("112.00")}]
        assert response.columns == ["value"]
        assert response.route_type == "source"
        assert response.receipt_id


@pytest.mark.parametrize("with_aggregate", [False, True])
@pytest.mark.parametrize("projection,having,expected", [
    (
        'SUM(DISTINCT "value") AS distinct_total, AVG(DISTINCT "value") AS distinct_average',
        "",
        [{"region": "UK", "distinct_total": 40, "distinct_average": 20}],
    ),
    (
        'SUM(DISTINCT "value") + AVG(DISTINCT "value") AS combined',
        "",
        [{"region": "UK", "combined": 60}],
    ),
    (
        'SUM("value") AS total',
        ' HAVING SUM(DISTINCT "value") = 40 AND AVG(DISTINCT "value") = 20',
        [{"region": "UK", "total": 50}],
    ),
])
async def test_distinct_totals_and_averages_preserve_source_answer(
    with_aggregate, projection, having, expected,
):
    """Bug-11239: usable ordinary statistics must not change DISTINCT values."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", root_rows=[
            {"r": "UK", "v": 10}, {"r": "UK", "v": 10}, {"r": "UK", "v": 30},
        ])
        if with_aggregate:
            aggregate_id = await _seed_sales_aggregate(
                factory, schema, ids, grain=("region",), measure_name="value",
                statistics=("sum", "count", "count_distinct"),
            )
            control = await _execute(factory, ids, principal=None, request=routes.ExecuteRequest(
                model_id=str(ids.root_model), protocol="jdbc",
                raw_query='SELECT region, SUM(value) AS total, COUNT(value) AS n '
                          'FROM phase3orders GROUP BY region',
            ))
            assert control.route_type == "aggregate"
            assert control.aggregate_id == str(aggregate_id)
            assert control.rows == [{"region": "UK", "total": 50, "n": 3}]
            distinct_count = await _execute(factory, ids, principal=None, request=routes.ExecuteRequest(
                model_id=str(ids.root_model), protocol="jdbc",
                raw_query='SELECT region, COUNT(DISTINCT value) AS n '
                          'FROM phase3orders GROUP BY region',
            ))
            assert distinct_count.route_type == "aggregate"
            assert distinct_count.aggregate_id == str(aggregate_id)
            assert distinct_count.rows == [{"region": "UK", "n": 2}]

        raw_query = f'SELECT region, {projection} FROM phase3orders GROUP BY region{having}'
        for force_route in ("source", None):
            response = await _execute(factory, ids, principal=None, request=routes.ExecuteRequest(
                model_id=str(ids.root_model), protocol="jdbc",
                raw_query=raw_query, force_route=force_route,
            ))
            assert response.route_type == "source"
            assert response.rows == expected
            assert response.receipt_id


async def _add_monthly_comparisons(factory, schema, ids, encoding, months, *, nested=False,
                                   key_encoding=None, comparison_values=None, default_agg="sum",
                                   comparison_type="integer", comparison_uda=False, comparison_hidden=False):
    """Declare three equivalent period-key shapes on the same private facts."""
    date_id, year_id, quarter_id, period_id, hierarchy_id = [uuid.uuid4() for _ in range(5)]
    period_type = "date" if encoding == "date" else "text" if encoding in ("-", "/", "") else "integer"
    comparison_id = uuid.uuid4()
    quarter_comparison_id = uuid.uuid4()
    async with factory() as db:
        await db.execute(text(
            f'ALTER TABLE "{schema}".phase3_orders_fact '
            f'ADD COLUMN d date, ADD COLUMN y integer, ADD COLUMN q integer, ADD COLUMN p {period_type}, '
            f'ADD COLUMN comparison_value {comparison_type}, ADD COLUMN quarter_identity integer'
        ))
        await db.execute(text(f'TRUNCATE "{schema}".phase3_orders_fact'))
        await db.execute(text(
            f'INSERT INTO "{schema}".phase3_orders_fact (region,value,d,y,q,p,comparison_value,quarter_identity) '
            'VALUES (:region,:value,:d,:y,:q,:p,:comparison_value,:quarter_identity)'
        ), [
            {"region": "UK", "value": 100 if year == 2025 else 150,
             "d": date(year, month, 15), "y": year,
             "q": year * 10 + (month - 1) // 3 + 1 if encoding != "repeat" else (month - 1) // 3 + 1,
             "comparison_value": comparison_values.get((year, month)) if comparison_values is not None else None,
             "quarter_identity": (month - 1) // 3 + 1,
             "p": (f"{year}{encoding}{month:02}" if period_type == "text" else
                   date(year, month, 1) if encoding == "date" else
                   year * 100 + month if encoding == "packed" else month)}
            for year, month in months
        ])
        db.add_all([
            ModelColumn(id=column_id, model_table_id=ids.root_table, column_name=name, data_type=dtype,
                        is_hidden=comparison_hidden and column_id == comparison_id)
            for column_id, name, dtype in (
                (date_id, "d", "date"), (year_id, "y", "integer"),
                (quarter_id, "q", "integer"), (period_id, "p", period_type),
                (comparison_id, "comparison_value", comparison_type),
                (quarter_comparison_id, "quarter_identity", "integer"),
            )
        ])
        await db.flush()
        dimensions = [
            Dimension(id=uuid.uuid4(), model_id=ids.root_model, name=name,
                      source_column_id=column_id, is_time_dim=True)
            for column_id, name in ((date_id, "observed_date"), (year_id, "year"),
                                    (quarter_id, "quarter"), (period_id, "period"),
                                    (comparison_id, "business_period"), (quarter_comparison_id, "business_quarter"))
        ]
        db.add_all(dimensions)
        comparison_attribute_id = comparison_id
        if comparison_uda:
            from shared.db.models import UserDefinedAttribute, UserDefinedAttributeColumnRef

            comparison_attribute_id = uuid.uuid4()
            db.add(UserDefinedAttribute(id=comparison_attribute_id, model_id=ids.root_model,
                table_id=ids.root_table, name="period_identity", expression="comparison_value",
                output_data_type=comparison_type, validated=True))
            await db.flush()
            db.add(UserDefinedAttributeColumnRef(attribute_id=comparison_attribute_id, column_id=comparison_id))
            dimension = next(d for d in dimensions if d.name == "business_period")
            dimension.source_column_id = None
            dimension.user_defined_attribute_id = comparison_attribute_id
        db.add(HierarchyDefinition(
            id=hierarchy_id, model_id=ids.root_model, name="Declared periods",
            type="explicit", dimension_kind="time", is_default_time=True,
            date_config={"source_attribute_id": str(date_id), "source_attribute_source": "physical_column"},
        ))
        await db.flush()
        levels = [(year_id, "year"), *([(quarter_id, "quarter")] if nested else []), (period_id, "month")]
        level_rows = [
            HierarchyLevel(id=uuid.uuid4(), hierarchy_id=hierarchy_id, ordinal=ordinal,
                           name=unit, key_attribute_id=column_id,
                           key_attribute_source="physical_column", time_unit=unit,
                           key_encoding=key_encoding if unit == "month" else None)
            for ordinal, (column_id, unit) in enumerate(levels)
        ]
        db.add_all(level_rows)
        await db.flush()
        if comparison_values is not None:
            for level in level_rows[1:]:
                db.add(HierarchyLevelAttribute(
                    level_id=level.id, attribute_id=quarter_comparison_id if level.time_unit == "quarter" else comparison_attribute_id,
                    attribute_source="user_defined_attribute" if comparison_uda and level.time_unit != "quarter" else "physical_column",
                    role="comparison",
                ))
        base = await db.get(Measure, ids.root_measure)
        base.date_dimension_column_id = date_id
        base.default_agg = default_agg
        db.add_all([
            Measure(id=uuid.uuid4(), model_id=ids.root_model, name=name,
                    source_column_id=ids.root_value, measure_type="standard", default_agg=default_agg,
                    variant_of_measure_id=ids.root_measure, variant_kind=kind,
                    variant_n=2 if name == "compound_two" else 1 if name == "compound_one" else None,
                    date_dimension_column_id=date_id, hierarchy_id=hierarchy_id, is_additive=False)
            for name, kind in (("prior", "prior_year"), ("growth", "yoy_growth"), ("growth_pct", "yoy_growth_pct"),
                               ("ytd_value", "ytd"), ("previous_value", "lag"),
                               ("prior_ytd", "ytd_prior_year"), ("compound_one", "cagr"), ("compound_two", "cagr"))
        ])
        await db.flush()
        version = await db.get(ModelVersion, ids.root_version)
        version.snapshot_json = await snapshot_model(ids.root_model, db)
        await db.commit()
    invalidate(ids.root_model)


@pytest.mark.parametrize("key_encoding", [None, "year_month_text_dash_unpadded"])
async def test_authored_text_period_ranges_return_postgres_rows(key_encoding, monkeypatch):
    """Bug-13632, Bug-13634, Bug-14109 and Bug-17715."""
    from sqlglot import Dialect

    statements = [
        ("SELECT period FROM phase3orders WHERE period >= '2025-9'", ["2025-9"]),
        ("SELECT period FROM phase3orders WHERE '2025-9' <= period", ["2025-9"]),
        ("SELECT period FROM phase3orders WHERE period >= CONCAT('2025-', '9')", ["2025-9"]),
        ("SELECT period FROM phase3orders GROUP BY period "
         "HAVING period BETWEEN '2025-10' AND '2025-9'", ["2025-10", "2025-9"]),
    ]
    totals = [
        "SELECT SUM(value) AS total FROM phase3orders WHERE period = '-2'",
        "SELECT SUM(value) AS total FROM phase3orders WHERE period = CAST(-2 AS TEXT)",
        "SELECT SUM(value) AS total FROM phase3orders WHERE year = -2",
    ]
    parse_counts = dict.fromkeys((statement for statement, _ in statements), 0)
    parser_type = type(Dialect.get_or_raise("postgres").parser())
    parse = parser_type.parse

    def count_request_parse(self, tokens, sql=None):
        if sql in parse_counts:
            parse_counts[sql] += 1
        return parse(self, tokens, sql=sql)

    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add")
        await _add_monthly_comparisons(
            factory, schema, ids, "-", [(2024, 1), (2025, 9), (2025, 10)], key_encoding=key_encoding,
        )
        persona_id = uuid.uuid4()
        async with factory() as db:
            await db.execute(text(
                f'UPDATE "{schema}".phase3_orders_fact SET p = :unpadded WHERE p = :padded'
            ), {"unpadded": "2025-9", "padded": "2025-09"})
            await db.execute(text(
                f'UPDATE "{schema}".phase3_orders_fact SET p = :period, y = -2, value = 10 WHERE y = 2024'
            ), {"period": "-2"})
            db.add(Persona(
                id=persona_id, model_id=ids.root_model, name="APAC", slug="apac",
                audience_roles=["tenant_admin"], default_filters={str(ids.root_dimension): "APAC"},
            ))
            await db.commit()

        monkeypatch.setattr(parser_type, "parse", count_request_parse)
        for statement, expected in statements:
            answer = await _execute(factory, ids, principal=None, request=routes.ExecuteRequest(
                model_id=str(ids.root_model), raw_query=statement, force_route="source",
            ))
            assert sorted(row["period"] for row in answer.rows) == expected
            assert parse_counts[statement] == 1
            async with factory() as db:
                count = await db.scalar(select(func.count()).select_from(QueryLog).where(
                    QueryLog.model_id == ids.root_model, QueryLog.raw_query == statement,
                ))
                assert count == 1

        async def total(statement):
            return await _execute(factory, ids, principal=None, request=routes.ExecuteRequest(
                model_id=str(ids.root_model), raw_query=statement,
            ))

        for statement in totals:
            assert (await total(statement)).rows == [{"total": 10}]
        scoped = await _execute(factory, ids, principal=None, persona_id=str(persona_id), request=routes.ExecuteRequest(
            model_id=str(ids.root_model), raw_query=totals[1], force_route="source",
        ))
        assert scoped.rows == [{"total": None}]
        for predicate in ("period = -2", "-2 = period", "period = 1", "period IN (-2, 1)",
                          "period NOT IN (-2, 1)", "period BETWEEN -2 AND 1"):
            with pytest.raises(HTTPException) as refused:
                await total(f"SELECT SUM(value) AS total FROM phase3orders WHERE {predicate}")
            assert "42883" in refused.value.detail


@pytest.mark.parametrize("encoding,declared", [("repeat", False), ("packed", False), ("date", False),
                                               ("packed", True), ("date", True)])
@pytest.mark.parametrize("nested", [False, True])
async def test_prior_year_and_growth_use_relative_period_paths(encoding, declared, nested):
    """Member identity changes neither a counterpart nor its returned number."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add")
        months = [(year, month) for year in (2025, 2026) for month in range(1, 13)]
        await _add_monthly_comparisons(factory, schema, ids, encoding, months, nested=nested,
                                       comparison_values=dict(zip(months, [m for y, m in months])) if declared else None)
        async with factory() as db:
            from src.rewrite.period_map import positioned_members_sql

            names = ["y", *(["q"] if nested else []), "p"]
            keys = [f"k{i}" for i in range(len(names))]
            members = (
                'SELECT ' + ','.join(f'{name} AS {key}' for name, key in zip(names, keys))
                + f',MIN(d) AS first_date FROM "{schema}".phase3_orders_fact GROUP BY '
                + ','.join(names)
            )
            positions = (await db.execute(text(positioned_members_sql(
                members, keys, ordinal_levels=range(1, len(keys)),
            )))).mappings().all()
            ordered = sorted(positions, key=lambda row: row["first_date"])
            paths = [tuple(row[f"p{i}"] for i in range(1, len(keys))) for row in ordered]
            assert len(paths) == 24 and paths[:12] == paths[12:]
            expected = [dict(row._mapping) for row in await db.execute(text(
                f'SELECT c.y AS year,c.p AS period,b.value AS prior, '
                'c.value-b.value AS growth,(c.value-b.value)/b.value AS growth_pct '
                f'FROM "{schema}".phase3_orders_fact c '
                f'LEFT JOIN "{schema}".phase3_orders_fact b ON b.d=c.d-INTERVAL \'1 year\' '
                'ORDER BY c.y,c.p'
            ))]
        response = await _execute(factory, ids, principal=None, request=routes.ExecuteRequest(
            model_id=str(ids.root_model), protocol="jdbc", force_route="source",
            raw_query='SELECT year,period,prior,growth,growth_pct FROM phase3orders '
                      'GROUP BY year,period ORDER BY year,period',
        ))
        unprovable = encoding != "repeat" and not declared
        if unprovable:
            expected = [{**row, "prior": None, "growth": None, "growth_pct": None} for row in expected]
        assert response.rows == expected
        assert ("cannot be matched" in response.reason) is unprovable
        current = [row for row in response.rows if row["year"] == 2026]
        assert len(current) == 12
        assert {(row["prior"], row["growth"], row["growth_pct"]) for row in current} == (
            {(None, None, None)} if unprovable else {(100, 50, Decimal("0.5"))}
        )
        first_key = "DATE '2026-01-01'" if encoding == "date" else "202601" if encoding == "packed" else "1"
        selected = await _execute(factory, ids, principal=None, request=routes.ExecuteRequest(
            model_id=str(ids.root_model), protocol="jdbc", force_route="source",
            raw_query=f'SELECT prior,growth,growth_pct FROM phase3orders WHERE year=2026 AND period={first_key}',
        ))
        assert selected.rows == ([{"prior": None, "growth": None, "growth_pct": None}] if unprovable
                                 else [{"prior": 100, "growth": 50, "growth_pct": Decimal("0.5")}])


# Bug-11028: time comparisons whose report cells an aggregate serves. Two
# regions over two years; APAC has no March 2025 (a current row without its
# counterpart) and no June 2026 (a counterpart row without a current row).
_PERIOD_FACTS = [
    (region, year, month, Decimal(value))
    for index, (region, year, month) in enumerate(
        (region, year, month)
        for region in ("EMEA", "APAC") for year in (2025, 2026) for month in range(1, 13)
        if not (region == "APAC" and (year, month) in ((2025, 3), (2026, 6)))
    )
    for value in [str(10 + 3 * index)]
]
_PERIOD_REPORT = (
    "SELECT region, year, period, prior, growth, ytd_value, previous_value, prior_ytd "
    "FROM phase3orders GROUP BY region, year, period ORDER BY region, year, period"
)


async def test_execute_declares_bound_period_members_with_their_scalar_types():
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add")
        await _add_monthly_comparisons(factory, schema, ids, "date", [(2025, 1), (2025, 2), (2026, 1)])

        for expression, declared_type, expected in [
            ("DATE_TRUNC('month', observed_date)", "timestamp", [
                (date(2025, 1, 1), 100), (date(2025, 2, 1), 100), (date(2026, 1, 1), 150),
            ]),
            ("EXTRACT(MONTH FROM observed_date)", "numeric", [(1, 250), (2, 100)]),
        ]:
            result = await _execute(factory, ids, principal=None, request=routes.ExecuteRequest(
                model_id=str(ids.root_model), protocol="jdbc", force_route="source",
                raw_query=f"SELECT {expression} AS bucket, SUM(value) AS total "
                          "FROM phase3orders GROUP BY 1 ORDER BY 1",
            ))
            assert [
                (value.date() if isinstance(value, datetime) else value, row["total"])
                for row in result.rows for value in (row["bucket"],)
            ] == expected
            answer = result.model_dump(mode="json")
            assert answer["column_roles"] == {"bucket": "dimension", "total": "measure"}
            assert answer["column_types"] == {"bucket": declared_type}


async def _seed_period_facts(factory, schema, ids) -> None:
    await _add_monthly_comparisons(factory, schema, ids, "repeat",
                                   [(year, month) for year in (2025, 2026) for month in range(1, 13)])
    async with factory() as db:
        await db.execute(text(f'TRUNCATE "{schema}".phase3_orders_fact'))
        await db.execute(text(
            f'INSERT INTO "{schema}".phase3_orders_fact (region, value, d, y, q, p) '
            "VALUES (:region, :value, :d, :y, :q, :p)"
        ), [{"region": region, "value": value, "d": date(year, month, 15), "y": year,
             "q": (month - 1) // 3 + 1, "p": month} for region, year, month, value in _PERIOD_FACTS])
        # Schema discovery records the text column's collation: the database's own.
        (await db.get(ModelColumn, ids.root_region)).source_collation = "__database_default__"
        version = await db.get(ModelVersion, ids.root_version)
        version.snapshot_json = await snapshot_model(ids.root_model, db)
        await db.commit()
    invalidate(ids.root_model)
    await _measure_connection(factory, ids)


async def _seed_period_aggregate(factory, schema, ids, grain: dict[str, str], *, stale=False) -> uuid.UUID:
    """A managed aggregate of the base measure at ``grain`` (dimension -> column)."""
    aggregate_id, target_id = uuid.uuid4(), uuid.uuid4()
    physical_table = f"phase3_period_aggregate_{uuid.uuid4().hex}"
    columns = ", ".join(f'"{column}"' for column in grain.values())
    async with factory() as db:
        await db.execute(text(
            f'CREATE TABLE "{schema}"."{physical_table}" AS SELECT {columns}, '
            f'SUM(value) AS "value__sum" FROM "{schema}"."phase3_orders_fact" GROUP BY {columns}'
        ))
        db.add(DataTarget(id=target_id, model_id=ids.root_model, project_connection_id=ids.connection,
                          target_type="postgresql", display_name="Period aggregate target",
                          config={"schema": schema}))
        await db.flush()
        db.add(AggregateDefinition(
            id=aggregate_id, model_id=ids.root_model, target_id=target_id,
            physical_table_name=physical_table, target_schema=schema,
            status="stale" if stale else "fresh", grain=list(grain), grain_physical_cols=list(grain.values()),
            built_for_version_id=ids.root_version, built_for_epoch=1,
            last_refreshed_at=datetime.now(timezone.utc) - (timedelta(days=30) if stale else timedelta()),
            is_stale=stale, creation_reason="manual",
        ))
        await db.flush()
        await record_aggregate_build_bindings(db, aggregate_id)
        db.add(AggregateColumn(aggregate_definition_id=aggregate_id, measure_id=ids.root_measure,
                               physical_col_name="value__sum", stat_type="sum", aggregation_function="sum"))
        await db.commit()
    invalidate_aggregate_inventory(ids.root_model)
    return aggregate_id


def _expected_period_report(regions) -> list[dict]:
    """The report computed from the inserted rows, independently of the product."""
    value = {(r, y, m): v for r, y, m, v in _PERIOD_FACTS}
    rows = []
    for region, year, month in sorted((r, y, m) for r, y, m, _v in _PERIOD_FACTS if r in regions):
        current = value[(region, year, month)]
        prior = value.get((region, year - 1, month))
        months = [m for m in range(1, 13) if (region, year, m) in value]
        # The neighbour is the previous member of the hierarchy, whose rows
        # come from every region; a region without rows there has no value.
        previous = (year, month - 1) if month > 1 else (year - 1, 12)
        rows.append({
            "region": region, "year": year, "period": month, "prior": prior,
            "growth": None if prior is None else current - prior,
            "ytd_value": sum(value[(region, year, m)] for m in months if m <= month),
            "previous_value": value.get((region, *previous)),
            "prior_ytd": sum(value[(region, year - 1, m)] for m in range(1, month + 1)
                             if (region, year - 1, m) in value) if year > 2025 else None,
        })
    return sorted(rows, key=lambda row: (row["region"], row["year"], row["period"]))


@pytest.mark.parametrize("row_security", [False, True])
async def test_time_comparisons_from_an_aggregate_match_the_source_route(row_security, monkeypatch):
    """Bug-11028: report cells from an aggregate, periods from the source, the source's numbers.

    The same report on the source route and on the composed route: identical
    rows, equal to the values computed from the inserted rows; under row
    security both routes see the caller's region only."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add")
        await _seed_period_facts(factory, schema, ids)
        aggregate_id = await _seed_period_aggregate(
            factory, schema, ids, {"region": "region", "year": "y", "period": "p"},
        )
        principal = _ADMIN_PRINCIPAL if row_security else None
        request = dict(model_id=str(ids.root_model), protocol="jdbc", raw_query=_PERIOD_REPORT)
        source = await _execute(factory, ids, principal=principal,
                                request=routes.ExecuteRequest(**request, force_route="source"))
        from src.api import governed_query, period_parts_execution
        from src.rewrite import source_sql

        prepare = AsyncMock(wraps=governed_query._prepare_request_stages)
        render = AsyncMock(wraps=source_sql._build_source_sql)
        monkeypatch.setattr(governed_query, "_prepare_request_stages", prepare)
        monkeypatch.setattr(source_sql, "_build_source_sql", render)
        attempt = period_parts_execution.answer_time_comparison_in_parts

        async def compare(body, preparation, *args, **kwargs):
            # Early dialect and volatility probes own independent traces.
            # The comparison must reuse the one routed report render.
            evidence = preparation.bound.source_evidence
            assert evidence.period_composition is not None
            # The nested member SELECT shares that trace with its parent.
            routed = [call.args[0].logical_query.raw_query for call in render.await_args_list
                      if call.args[0].source_evidence is evidence]
            assert routed.count(_PERIOD_REPORT) == 1
            render.reset_mock()
            return await attempt(body, preparation, *args, **kwargs)

        monkeypatch.setattr(period_parts_execution, "answer_time_comparison_in_parts", compare)
        composed = await _execute(factory, ids, principal=principal, request=routes.ExecuteRequest(**request))
        expected = _expected_period_report({"EMEA"} if row_security else {"EMEA", "APAC"})
        assert source.route_type == "source" and source.rows == expected
        assert composed.rows == source.rows
        assert composed.route_type == "composite" and composed.aggregate_id == str(aggregate_id)
        # One admission for each of the report, its base cells and its calendar.
        queries = [call.args[0].raw_query for call in prepare.await_args_list]
        assert len(queries) == len(set(queries)) == 3
        assert all(call.args[0].logical_query.raw_query != _PERIOD_REPORT
                   for call in render.await_args_list)
        assert composed.reason.startswith("time comparison answered from 2 governed part(s)")
        assert "periods from the source" in composed.reason and len(composed.part_receipt_ids) == 2


async def _disclosure_client(factory, ids, monkeypatch):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from jose import jwt
    from shared.auth import middleware
    from shared.config.settings import get_settings
    from shared.db import session
    from shared.db.models import LocalUser
    from src.api import headless

    settings = get_settings()
    headers = {}
    async with factory() as db:
        (await db.get(RowSecurityRule, ids.root_rule)).is_enabled = False
        for role in ("model_viewer", "modeler"):
            email = f"{role}@disclosure.test"
            account_id = uuid.uuid4()
            db.add(LocalUser(id=account_id, username=email, email=email, role="member", hashed_password="unused"))
            db.add(UserAccessBinding(user_identity=email, role=role, project_id=ids.project))
            token = jwt.encode({
                "sub": email, "tenant_id": _TENANT, "role": "member", "account_id": str(account_id),
                "exp": datetime.now(UTC) + timedelta(minutes=5),
            }, settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)
            headers[role] = {"Authorization": f"Bearer {token}"}
        await db.commit()

    async def tenant_db(tenant):
        assert tenant == _TENANT
        async with factory() as db:
            reset_request_pins()
            yield db

    monkeypatch.setattr(session, "get_tenant_db", tenant_db)
    monkeypatch.setattr(middleware, "get_tenant_db", tenant_db)
    monkeypatch.setattr(headless, "get_tenant_db", tenant_db)
    app = FastAPI()
    app.include_router(routes.router)
    app.include_router(headless.router)
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test"), headers


async def test_composed_period_explanation_releases_artifact_only_to_model_author(monkeypatch):
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add")
        await _seed_period_facts(factory, schema, ids)
        aggregate_id = await _seed_period_aggregate(
            factory, schema, ids, {"region": "region", "year": "y", "period": "p"},
        )
        client, headers = await _disclosure_client(factory, ids, monkeypatch)
        query = {
            "model_id": str(ids.root_model), "protocol": "jdbc",
            "raw_query": _PERIOD_REPORT,
        }
        async with client:
            viewer = await client.post("/execute", json=query, headers=headers["model_viewer"])
            author = await client.post("/execute", json=query, headers=headers["modeler"])
        assert viewer.status_code == author.status_code == 200, (viewer.text, author.text)
        public, diagnostic = viewer.json(), author.json()
        assert public["rows"] == diagnostic["rows"]
        assert len(public["rows"]) == len(_PERIOD_FACTS)
        assert public["route_type"] == diagnostic["route_type"] == "composite", (
            public["reason"], diagnostic["reason"],
        )
        assert public["aggregate_id"] is None and diagnostic["aggregate_id"] == str(aggregate_id)
        assert str(aggregate_id) not in viewer.text and str(aggregate_id) in diagnostic["reason"]
        for body in (public, diagnostic):
            assert "from the aggregate" in body["reason"] or f"from aggregate {aggregate_id}" in body["reason"]
            assert "periods from the source" in body["reason"]
        assert public["part_routes"] == diagnostic["part_routes"]
        assert [part["route_type"] for part in public["part_routes"]] == ["aggregate", "source"]
        assert public["part_routes"][0]["last_refreshed_at"]
        assert public["part_routes"][1]["last_refreshed_at"] is None


@pytest.mark.real_population_resolvers
async def test_headless_route_disclosure_and_rejected_acceleration_use_safe_reasons(monkeypatch):
    from shared.config import bootstrap
    from src.api import headless
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.routing import pocket_matcher
    from test_cross_connection_parity import CASE_INSENSITIVE, CASE_SENSITIVE, _conn

    monkeypatch.setitem(bootstrap._SNAPSHOT, "pocket.enabled", True)
    monkeypatch.setattr(pocket_matcher, "get_setting", AsyncMock(return_value=True))
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", operand_count=1)
        client, headers = await _disclosure_client(factory, ids, monkeypatch)
        async with factory() as db:
            (await db.get(ModelColumn, ids.root_region)).source_collation = "__database_default__"
            (await db.get(ModelVersion, ids.root_version)).snapshot_json = await snapshot_model(ids.root_model, db)
            source = await db.get(ProjectConnection, ids.connection)
            mismatch_id = uuid.uuid4()
            db.add(ProjectConnection(
                id=mismatch_id, project_id=ids.project, display_name="Other measured connection",
                connection_type="postgresql", encrypted_credentials=source.encrypted_credentials,
                config={"schema": schema, **_conn(mismatch_id, CASE_INSENSITIVE).config},
            ))
            source.config = {**source.config, **_conn(ids.connection, CASE_SENSITIVE).config}
            await db.commit()
        invalidate(ids.root_model)
        body = {
            "project_id": str(ids.project), "model_id": str(ids.root_model),
            "measures": ["value"], "dimensions": ["region"],
            "filters": [{"dimension": "region", "operator": "eq", "value": "EMEA"}],
        }
        query = {
            "model_id": str(ids.root_model), "protocol": "jdbc",
            "raw_query": "SELECT region, SUM(value) AS value FROM phase3orders WHERE region = 'EMEA' GROUP BY region",
        }

        async def check_headless(route, artifact_id=None):
            for role, auth in headers.items():
                response = await client.post("/api/v1/headless/query", json=body, headers=auth)
                assert response.status_code == 200, response.text
                result = response.json()
                assert result["rows"] == [{"region": "EMEA", "value": 12}]
                detail = result["route"]
                assert detail["route_type"] == route, detail
                if artifact_id and role == "modeler":
                    assert detail[f"{route}_id"] == str(artifact_id)
                else:
                    assert detail["aggregate_id"] is detail["pocket_id"] is None
                    if artifact_id:
                        assert str(artifact_id) not in response.text

        async def check_refusal(kind, artifact_id):
            for path in ("/execute", "/explain"):
                response = await client.post(
                    path, json={**query, "force_route": kind}, headers=headers["model_viewer"],
                )
                assert response.status_code == 422, response.text
                detail = response.json()["detail"]
                assert detail["error_type"] == "no_aggregate_match"
                assert f"requested {kind} route" in detail["message"]
                assert str(artifact_id) not in response.text and "measured:" not in response.text

        async with client:
            await check_headless("source")
            agg_id = await _seed_sales_aggregate(factory, schema, ids, grain=("region",), measure_name="value")
            await check_headless("aggregate", agg_id)
            async with factory() as db:
                aggregate = await db.get(AggregateDefinition, agg_id)
                target = await db.get(DataTarget, aggregate.target_id)
                target.project_connection_id = mismatch_id
                await db.commit()
            await routes._evict_model_caches(str(ids.root_model))
            for role, auth in headers.items():
                response = await client.post("/api/v1/headless/query", json=body, headers=auth)
                assert response.status_code == 200, response.text
                result = response.json()
                assert result["rows"] == [{"region": "EMEA", "value": 12}]
                assert result["route"]["route_type"] == "source"
                reason = result["route"]["reason"]
                if role == "modeler":
                    assert str(agg_id) in reason and "measured: text" in reason
                else:
                    assert "text comparison" in reason and str(agg_id) not in response.text
            await check_refusal("aggregate", agg_id)
            async with factory() as db:
                source = await db.get(ProjectConnection, ids.connection)
                target_connection = await db.get(ProjectConnection, mismatch_id)
                target_connection.config = dict(source.config)
                (await db.get(ModelColumn, ids.root_region)).source_collation = "C"
                (await db.get(ModelVersion, ids.root_version)).snapshot_json = await snapshot_model(ids.root_model, db)
                await db.commit()
            await routes._evict_model_caches(str(ids.root_model))
            for path in ("/execute", "/explain"):
                response = await client.post(path, json=query, headers=headers["model_viewer"])
                assert response.status_code == 200, response.text
                result = response.json()
                assert result["route_type"] == "source"
                assert "text column collation" in result["reason"]
                assert str(agg_id) not in response.text
            async with factory() as db:
                aggregate = await db.get(AggregateDefinition, agg_id)
                aggregate.status = "stale"
                aggregate.is_stale = True
                await db.commit()
            pocket_query = parse_sql_to_ir(query["raw_query"], str(ids.root_model), protocol="headless")
            pocket_id = await _install_root_test_pocket(factory, schema, ids, pocket_query.query_fingerprint)
            await routes._evict_model_caches(str(ids.root_model))
            route_query = headless.route_query

            async def route_pocket_statement(bound, db, **scope):
                # Keep the structured bind and give the pocket SQL for the same request.
                return await route_query(
                    replace(bound, logical_query=pocket_query), db, force_route="pocket", **scope,
                )

            with monkeypatch.context() as pocket_statement:
                pocket_statement.setattr(headless, "route_query", route_pocket_statement)
                await check_headless("pocket", pocket_id)
            async with factory() as db:
                pocket = await db.get(PocketDefinition, pocket_id)
                target = await db.get(DataTarget, pocket.target_id)
                target.project_connection_id = mismatch_id
                await db.commit()
            await routes._evict_model_caches(str(ids.root_model))
            await check_refusal("pocket", pocket_id)


@pytest.mark.parametrize("case", ["stale", "no_period_key", "division"])
async def test_a_time_comparison_stays_on_the_source_when_the_aggregate_cannot_serve(case):
    """Bug-11028: a stale aggregate, one without the period key, or a division
    in the comparison: today's source answer, never a refusal."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add")
        await _seed_period_facts(factory, schema, ids)
        grain = {"region": "region", "year": "y"} if case == "no_period_key" else {
            "region": "region", "year": "y", "period": "p"}
        await _seed_period_aggregate(factory, schema, ids, grain, stale=case == "stale")
        query = (_PERIOD_REPORT.replace("prior_ytd", "growth_pct") if case == "division" else _PERIOD_REPORT)
        request = dict(model_id=str(ids.root_model), protocol="jdbc", raw_query=query)
        source = await _execute(factory, ids, principal=None,
                                request=routes.ExecuteRequest(**request, force_route="source"))
        served = await _execute(factory, ids, principal=None, request=routes.ExecuteRequest(**request))
        assert served.route_type == "source" and served.rows == source.rows and len(source.rows) == 46


@pytest.mark.parametrize("encoding", ["repeat", "packed", "date"])
@pytest.mark.parametrize("filtered", [False, True])
async def test_incomplete_period_history_distinguishes_missing_and_unprovable(encoding, filtered, monkeypatch):
    """Bug-11313 (owner decision): a comparison whose counterpart cannot be proven is empty
    and explained, not a refused report; every period and every other value is kept."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add")
        months = [(2025, month) for month in range(10, 13)] + [(2026, month) for month in range(1, 11)]
        await _add_monthly_comparisons(factory, schema, ids, encoding, months)
        first_key = "DATE '2026-01-01'" if encoding == "date" else "202601" if encoding == "packed" else "1"
        raw = (f'SELECT prior,ytd_value,previous_value FROM phase3orders WHERE year=2026 AND period={first_key}'
               if filtered else 'SELECT year,period,value,prior,growth,ytd_value,previous_value FROM phase3orders '
                                'GROUP BY year,period ORDER BY year,period')
        request = routes.ExecuteRequest(model_id=str(ids.root_model), protocol="jdbc", force_route="source", raw_query=raw)
        response = await _execute(factory, ids, principal=None, request=request)
        # A repeated month key is its own counterpart (October 2025 for October 2026) or is
        # missing (January 2025). A unique key under the shorter 2025 has no provable position.
        unprovable = encoding != "repeat"
        assert ("cannot be matched" in response.reason) is unprovable
        if encoding == "packed" and not filtered:
            client, headers = await _disclosure_client(factory, ids, monkeypatch)
            async with client:
                viewer = await client.post(
                    "/execute", json=request.model_dump(mode="json"), headers=headers["model_viewer"],
                )
            assert viewer.status_code == 200, viewer.text
            assert "cannot be matched" in viewer.json()["reason"]
        if filtered:
            # January 2026: to date 150; the previous month, December 2025, 100.
            assert response.rows == [{"prior": None, "ytd_value": 150, "previous_value": 100}]
            return
        expected, to_date, previous = [], {}, None
        for year, month in months:
            value = 100 if year == 2025 else 150
            to_date[year] = to_date.get(year, 0) + value
            prior = 100 if not unprovable and (year - 1, month) in months else None
            period = date(year, month, 1) if encoding == "date" else year * 100 + month if encoding == "packed" else month
            expected.append({"year": year, "period": period, "value": value, "prior": prior,
                             "growth": None if prior is None else value - prior,
                             "ytd_value": to_date[year], "previous_value": previous})
            previous = value
        assert response.rows == expected


@pytest.mark.parametrize("encoding,key_encoding,declared", [
    ("packed", None, False), ("repeat", None, False),
    ("packed", "year_month_integer", False), ("repeat", "month_integer", False),
    ("-", "year_month_text_dash", False), ("", "year_month_text", False),
    ("/", None, True), ("/", None, False),
])
async def test_sparse_year_comparisons_match_declared_business_identity(encoding, key_encoding, declared):
    """Equal widths and spelling cannot move January to a different month."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add")
        months = [(2025, 1), (2025, 2), (2025, 5), (2026, 1), (2026, 7)]
        await _add_monthly_comparisons(factory, schema, ids, encoding, months,
            key_encoding=key_encoding, comparison_values={p: p[1] for p in months} if declared else None)
        response = await _execute(factory, ids, principal=None, request=routes.ExecuteRequest(
            model_id=str(ids.root_model), protocol="jdbc", force_route="source",
            raw_query="SELECT year,period,value,prior FROM phase3orders GROUP BY year,period ORDER BY year,period",
        ))
        known = encoding == "repeat" or key_encoding is not None or declared
        assert [r["prior"] for r in response.rows] == [None, None, None, 100 if known else None, None]
        assert [r["value"] for r in response.rows] == [100, 100, 100, 150, 150]
        assert ("cannot be matched" in response.reason) is not known

@pytest.mark.parametrize("values", [
    {(2025, 1): 1, (2025, 2): 1, (2026, 1): 1, (2027, 1): 1},
    {(2025, 1): 1, (2025, 2): 2, (2026, 1): None, (2027, 1): 1},
])
async def test_unknown_or_ambiguous_identity_affects_only_its_pair(values):
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add")
        await _add_monthly_comparisons(factory, schema, ids, "packed", list(values), comparison_values=values)
        request = routes.ExecuteRequest(model_id=str(ids.root_model), protocol="jdbc", force_route="source",
            raw_query="SELECT year,period,value,prior FROM phase3orders GROUP BY year,period ORDER BY year,period")
        response = await _execute(factory, ids, principal=None, request=request)
        assert len(response.rows) == 4
        assert all(r["prior"] is None for r in response.rows[:3])
        assert response.rows[-1]["prior"] == (150 if values[(2026, 1)] is not None else None)
        assert "cannot be matched" in response.reason
        if values[(2026, 1)] is not None:
            ranked = await _execute(factory, ids, principal=None, request=request.model_copy(update={
                "raw_query": "SELECT year,period,value,prior FROM phase3orders GROUP BY year,period "
                             "HAVING prior > 0 ORDER BY prior DESC LIMIT 1",
            }))
            assert ranked.rows == [response.rows[-1]]


@pytest.mark.parametrize("encoding", ["repeat", "packed"])
@pytest.mark.parametrize("declared", [False, True])
async def test_equal_width_disjoint_years_cannot_pair_different_months(encoding, declared):
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add")
        await _add_monthly_comparisons(factory, schema, ids, encoding,
            [(2025, 10), (2025, 11), (2025, 12), (2026, 1), (2026, 2), (2026, 3)],
            key_encoding=("month_integer" if encoding == "repeat" else "year_month_integer") if declared else None)
        response = await _execute(factory, ids, principal=None, request=routes.ExecuteRequest(
            model_id=str(ids.root_model), protocol="jdbc", force_route="source",
            raw_query="SELECT year,period,value,prior FROM phase3orders GROUP BY year,period ORDER BY year,period",
        ))
        assert len(response.rows) == 6
        assert all(r["prior"] is None for r in response.rows)
        assert ("cannot be matched" in response.reason) is not declared


@pytest.mark.parametrize("duplicate_intermediate", [False, True])
async def test_compound_growth_ambiguity_is_local_to_the_selected_year_pair(duplicate_intermediate):
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add")
        values = {(2025, 1): 1, (2025, 2): 1, (2026, 1): 1, (2027, 1): 1, (2028, 1): 1}
        if duplicate_intermediate:
            values[(2027, 2)] = 1
        await _add_monthly_comparisons(factory, schema, ids, "packed", list(values), comparison_values=values)
        if duplicate_intermediate:
            async with factory() as db:
                await db.execute(text(
                    f'UPDATE "{schema}".phase3_orders_fact SET value = '
                    'CASE WHEN y=2026 THEN 100 WHEN y=2028 THEN 121 ELSE value END'
                ))
                await db.commit()
        response = await _execute(factory, ids, principal=None, request=routes.ExecuteRequest(
            model_id=str(ids.root_model), protocol="jdbc", force_route="source",
            raw_query="SELECT year,period,prior,compound_one,compound_two FROM phase3orders GROUP BY year,period ORDER BY year,period",
        ))
        earlier = next(row for row in response.rows if row["period"] == 202701)
        assert earlier["prior"] == (None if duplicate_intermediate else 150)
        assert earlier["compound_one"] == (None if duplicate_intermediate else 0)
        assert earlier["compound_two"] is None
        expected = Decimal("0.1") if duplicate_intermediate else 0
        assert response.rows[-1]["compound_two"] == pytest.approx(expected)
        selected = await _execute(factory, ids, principal=None, request=routes.ExecuteRequest(
            model_id=str(ids.root_model), protocol="jdbc", force_route="source",
            raw_query="SELECT value,ytd_value,compound_one,compound_two FROM phase3orders WHERE year=2028 AND period=202801",
        ))
        assert selected.rows == [{
            "value": 121 if duplicate_intermediate else 150,
            "ytd_value": 121 if duplicate_intermediate else 150,
            "compound_one": None if duplicate_intermediate else 0,
            "compound_two": pytest.approx(expected),
        }]
        assert ("cannot be matched" in selected.reason) is duplicate_intermediate


async def test_compound_growth_keeps_other_group_coordinates_including_null():
    """Bug-11828: duplicate intermediate cells must not hide either slice's start."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add")
        values = {(2025, 1): 1, (2026, 1): 1, (2026, 2): 1, (2027, 1): 1}
        await _add_monthly_comparisons(factory, schema, ids, "packed", list(values), comparison_values=values)
        async with factory() as db:
            # This fixture normally requires a region; this case models a
            # nullable dimension so its NULL-safe grouping is exercised.
            await db.execute(text(f'ALTER TABLE "{schema}".phase3_orders_fact ALTER COLUMN region DROP NOT NULL'))
            await db.execute(text(
                f'UPDATE "{schema}".phase3_orders_fact SET value = '
                'CASE WHEN y=2025 THEN 100 WHEN y=2027 THEN 121 ELSE value END'
            ))
            await db.execute(text(
                f'INSERT INTO "{schema}".phase3_orders_fact '
                '(region,value,d,y,q,p,comparison_value,quarter_identity) '
                'SELECT NULL, CASE WHEN y=2025 THEN 200 WHEN y=2027 THEN 288 ELSE value END, '
                f'd,y,q,p,comparison_value,quarter_identity FROM "{schema}".phase3_orders_fact'
            ))
            await db.commit()
        response = await _execute(factory, ids, principal=None, request=routes.ExecuteRequest(
            model_id=str(ids.root_model), protocol="jdbc", force_route="source",
            raw_query="SELECT region,year,period,compound_two FROM phase3orders "
                      "GROUP BY region,year,period ORDER BY year,period",
        ))
        current = {row["region"]: row["compound_two"] for row in response.rows if row["year"] == 2027}
        assert current == {"UK": pytest.approx(Decimal("0.1")), None: pytest.approx(Decimal("0.2"))}


@pytest.mark.parametrize("comparison_type,pair", [
    ("boolean", (True, False)),
    ("uuid", (uuid.UUID(int=1), uuid.UUID(int=2))),
    ("numeric", (Decimal("1.00"), Decimal("2.00"))),
    ("text", ("first", "second")),
    ("date", (date(2000, 1, 1), date(2000, 2, 1))),
    ("timestamp", (datetime(2000, 1, 1), datetime(2000, 2, 1))),
])
@pytest.mark.parametrize("comparison_uda", [False, True])
async def test_scalar_comparison_fields_preserve_native_equality(comparison_type, pair, comparison_uda):
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add")
        values = {(2025, 1): pair[0], (2025, 2): pair[1], (2026, 1): pair[0], (2026, 7): pair[1]}
        if comparison_type == "numeric":
            values[(2026, 1)] = Decimal("1.0")
        await _add_monthly_comparisons(factory, schema, ids, "packed", list(values),
            comparison_values=values, comparison_type=comparison_type, comparison_uda=comparison_uda,
            comparison_hidden=True)
        for projection in ("value,ytd_value,prior", "prior,ytd_value,value"):
            response = await _execute(factory, ids, principal=None, request=routes.ExecuteRequest(
                model_id=str(ids.root_model), protocol="jdbc", force_route="source",
                raw_query=f"SELECT {projection} FROM phase3orders WHERE year=2026 AND period=202601",
            ))
            assert response.rows == [{"value": 150, "ytd_value": 150, "prior": 100}]
            assert "cannot be matched" not in response.reason


@pytest.mark.parametrize("missing_key", [False, True])
async def test_inconsistent_or_null_period_identity_keeps_ordinary_values_and_explains(missing_key):
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add")
        values = {(2025, 1): 1, (2026, 1): 1}
        await _add_monthly_comparisons(factory, schema, ids, "packed", list(values), comparison_values=values)
        async with factory() as db:
            if missing_key:
                await db.execute(text(f'UPDATE "{schema}".phase3_orders_fact SET comparison_value=NULL,p=NULL WHERE y=2026'))
            else:
                await db.execute(text(f'INSERT INTO "{schema}".phase3_orders_fact '
                    '(region,value,d,y,q,p,comparison_value) VALUES (\'UK\',50,\'2026-01-16\',2026,20261,202601,2)'))
            await db.commit()
        response = await _execute(factory, ids, principal=None, request=routes.ExecuteRequest(
            model_id=str(ids.root_model), protocol="jdbc", force_route="source",
            raw_query="SELECT year,period,value,prior FROM phase3orders GROUP BY year,period ORDER BY year,period",
        ))
        assert response.rows[-1]["value"] == (150 if missing_key else 200)
        assert response.rows[-1]["prior"] is None
        assert "cannot be matched" in response.reason


@pytest.mark.parametrize("aggregation,expected", [("sum", 600), ("avg", 200), ("count", 3),
                                                   ("min", 150), ("max", 300)])
async def test_filtered_comparison_report_uses_each_bare_measures_aggregation(aggregation, expected):
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add")
        await _add_monthly_comparisons(factory, schema, ids, "packed",
            [(2025, 1), (2025, 2), (2026, 1), (2026, 2)],
            key_encoding="year_month_integer", default_agg=aggregation)
        async with factory() as db:
            await db.execute(text(f'INSERT INTO "{schema}".phase3_orders_fact '
                '(region,value,d,y,q,p) VALUES (\'UK\',300,\'2026-01-16\',2026,20261,202601)'))
            await db.commit()
        for name in ("prior", "ytd_value", "previous_value"):
            response = await _execute(factory, ids, principal=None, request=routes.ExecuteRequest(
                model_id=str(ids.root_model), protocol="jdbc", force_route="source",
                raw_query=f"SELECT value,{name} FROM phase3orders WHERE year=2026 AND period IN (202601,202602)",
            ))
            assert response.rows[0]["value"] == expected
            assert response.rows[0][name] == (expected if name == "ytd_value" else
                {"sum": 200, "avg": 100, "count": 2, "min": 100, "max": 100}[aggregation] if name == "prior" else
                {"sum": 550, "avg": pytest.approx(Decimal(550) / 3), "count": 3, "min": 100, "max": 300}[aggregation])
        ordinary = await _execute(factory, ids, principal=None, request=routes.ExecuteRequest(
            model_id=str(ids.root_model), protocol="jdbc", force_route="source",
            raw_query="SELECT value FROM phase3orders WHERE year=2026 AND period=202601",
        ))
        assert sorted(r["value"] for r in ordinary.rows) == [150, 300]


@pytest.mark.parametrize("aggregation,behavior,own,prior", [
    ("count_distinct", None, 2, 1), ("sum", "last_non_empty", 300, 100),
])
async def test_bare_selected_distinct_and_closing_values_are_empty_for_multiple_periods(aggregation, behavior, own, prior):
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add")
        await _add_monthly_comparisons(factory, schema, ids, "repeat",
            [(2025, 1), (2025, 2), (2026, 1), (2026, 2)], default_agg=aggregation)
        async with factory() as db:
            base = await db.get(Measure, ids.root_measure)
            base.semi_additive_behavior = behavior
            await db.execute(text(f'INSERT INTO "{schema}".phase3_orders_fact '
                '(region,value,d,y,q,p) VALUES (\'UK\',300,\'2026-01-16\',2026,1,1)'))
            version = await db.get(ModelVersion, ids.root_version)
            version.snapshot_json = await snapshot_model(ids.root_model, db)
            await db.commit()
        invalidate(ids.root_model)
        request = routes.ExecuteRequest(model_id=str(ids.root_model), protocol="jdbc", force_route="source",
            raw_query="SELECT value,prior FROM phase3orders WHERE year=2026 AND period=1")
        single = await _execute(factory, ids, principal=None, request=request)
        assert single.rows == [{"value": own, "prior": prior}]
        multiple = await _execute(factory, ids, principal=None, request=request.model_copy(update={
            "raw_query": "SELECT value,prior FROM phase3orders WHERE year=2026 AND period IN (1,2)",
        }))
        assert multiple.rows == [{"value": None, "prior": None}]
        assert "cannot be matched" in multiple.reason


async def test_filtered_report_rebinds_each_bare_measure_at_its_own_default():
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add")
        await _add_monthly_comparisons(factory, schema, ids, "repeat",
            [(2025, 1), (2026, 1)], default_agg="avg")
        async with factory() as db:
            db.add(Measure(id=uuid.uuid4(), model_id=ids.root_model, name="events",
                source_column_id=ids.root_value, measure_type="standard", default_agg="count"))
            await db.execute(text(f'INSERT INTO "{schema}".phase3_orders_fact '
                '(region,value,d,y,q,p) VALUES (\'UK\',300,\'2026-01-16\',2026,1,1)'))
            version = await db.get(ModelVersion, ids.root_version)
            version.snapshot_json = await snapshot_model(ids.root_model, db)
            await db.commit()
        invalidate(ids.root_model)
        response = await _execute(factory, ids, principal=None, request=routes.ExecuteRequest(
            model_id=str(ids.root_model), protocol="jdbc", force_route="source",
            raw_query="SELECT value,events,prior FROM phase3orders WHERE year=2026 AND period=1",
        ))
        assert response.rows == [{"value": 225, "events": 2, "prior": 100}]


@pytest.mark.parametrize("grouped", [True, False])
@pytest.mark.parametrize("without_receipt", [False, True])
async def test_combined_time_comparisons_keep_the_public_explanation(grouped, without_receipt, monkeypatch):
    """Bug-11372: composition keeps the explanation, not child diagnostics."""
    from src.rewrite.period_operations import CORRESPONDENCE_PREFIX, unproven_counterpart_note

    months = [(2025, m) for m in (10, 11, 12)] + [(2026, m) for m in (1, 2, 3)]
    executions = []
    child_evidence = []
    combined = []
    execute_child = routes.execute_routed_query
    execute_operands = routes._execute_selected_composite_operands
    combine = routes.stage_and_combine_row_aligned_operands

    async def observe_execution(bound, decision, db):
        executions.append(decision.route_type)
        return await execute_child(bound, decision, db)

    async def observe_operands(*args, **kwargs):
        evidence = await execute_operands(*args, **kwargs)
        child_evidence.extend(child for child in evidence if child is not None)
        return evidence

    async def observe_combination(*args, **kwargs):
        result = await combine(*args, **kwargs)
        combined.append(result)
        return result

    monkeypatch.setattr(qr_routed_execution, "execute_routed_query", observe_execution)
    monkeypatch.setattr('src.api.composite_execution._execute_selected_composite_operands', observe_operands)
    monkeypatch.setattr('src.composition.row_aligned_runtime.stage_and_combine_row_aligned_operands', observe_combination)
    if without_receipt:
        monkeypatch.setattr('src.api.composite_execution._best_effort_operand_receipt_draft', lambda **kwargs: None)
        monkeypatch.setattr('src.api.composite_execution._best_effort_parent_receipt_draft', lambda **kwargs: None)
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed_same_model_sales_budget(factory, schema)
        await _clear_published_semantic_programs(factory, ids)
        async with factory() as db:
            await db.execute(text(f'ALTER TABLE "{schema}".phase3_orders_fact '
                'ADD COLUMN region text, ALTER COLUMN sales_region_key SET DEFAULT 101'))
            await db.commit()
        await _add_monthly_comparisons(factory, schema, ids, "packed", months)
        async with factory() as db:
            period = (await db.execute(select(Dimension).join(
                ModelColumn, Dimension.source_column_id == ModelColumn.id,
            ).where(Dimension.model_id == ids.root_model, Dimension.is_time_dim.is_(True),
                ModelColumn.model_table_id == ids.root_table, ModelColumn.column_name == "p",
            ))).scalar_one()
            binding = await db.get(FactGroupDimensionBinding, ids.root_period_binding)
            binding.dimension_id = period.id
            await db.execute(text(f'TRUNCATE "{schema}".phase3_payments_fact'))
            await db.execute(text(f'INSERT INTO "{schema}".phase3_payments_fact '
                '(budget_region_code,budget_period_key,value) VALUES (101,:p,25)'),
                [{"p": y * 100 + m} for y, m in months])
            await db.flush()
            version = await db.get(ModelVersion, ids.root_version)
            version.snapshot_json = await snapshot_model(ids.root_model, db)
            await db.commit()
        invalidate(ids.root_model)
        projection = 'SUM(actual_sales) AS actual_sales,SUM(prior) AS prior,SUM(budget) AS budget'
        raw = (f'SELECT shared_period,{projection} FROM phase3orders '
               'GROUP BY shared_period ORDER BY shared_period' if grouped else
               f'SELECT {projection} FROM phase3orders WHERE shared_period=202601')
        expected = ([{"shared_period": y * 100 + m, "actual_sales": 100 if y == 2025 else 150,
                      "prior": None, "budget": 25} for y, m in months] if grouped else
                    [{"actual_sales": 150, "prior": None, "budget": 25}])
        note = unproven_counterpart_note([[1]], [CORRESPONDENCE_PREFIX + "0"])
        responses = []
        for force_route in ("source", None, None):
            executions.clear()
            child_evidence.clear()
            combined.clear()
            response = await _execute(factory, ids,
                principal=_ADMIN_PRINCIPAL,
                request=routes.ExecuteRequest(model_id=str(ids.root_model), protocol="jdbc",
                    raw_query=raw, force_route=force_route))
            assert response.route_type == "composite"
            assert response.rows == expected
            assert bool(response.receipt_id) is not without_receipt
            assert set(response.columns) == set(expected[0])
            assert all(set(row) == set(expected[0]) for row in response.rows)
            if force_route == "source":
                assert executions and all(route == "source" for route in executions)
                assert sum(note in child.decision.reason for child in child_evidence) == 1
            else:
                assert not executions
                assert child_evidence and all(child.reused_generation is not None for child in child_evidence)
                assert sum(child.reused_generation.comparison_unavailable for child in child_evidence) == 1
                assert len(combined) == 1
            responses.append(response)
        assert all(response.reason.count(note) == 1 for response in responses)
        assert all(response.reason == f"local composite semantic-program composition. {note}"
                   for response in responses)


@pytest.mark.parametrize("having", [
    "COUNT(*) / 2 > 1.4",              # three rows: 1.5, not the whole number 1
    "COALESCE(COUNT(*) / 0, 1) = 1",   # a zero divisor gives an empty value, not a failed query
])
async def test_a_division_over_a_row_count_alone_follows_the_division_rule(having):
    """Bug-11317: a statement that reads no column still divides as a number."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", root_rows=[
            {"r": "A", "v": 100}, {"r": "A", "v": 0}, {"r": "B", "v": 60},
        ])
        answer = await _execute(factory, ids, principal=None, request=routes.ExecuteRequest(
            model_id=str(ids.root_model), protocol="jdbc", force_route="source",
            raw_query=f"SELECT COUNT(*) AS n FROM phase3orders HAVING {having}",
        ))
        assert answer.route_type == "source"
        assert answer.rows == [{"n": 3}]


@pytest.mark.parametrize("projection,grouping,having,expected", [
    ('COUNT(value) AS n', "", "", [{"n": 0}]),
    ('COUNT(value) AS n', "", ' HAVING COUNT(value) = 0', [{"n": 0}]),
    ('COUNT(*) AS n', "", "", [{"n": 0}]),
    ('COUNT(1) AS n', "", ' HAVING COUNT(1) = 0', [{"n": 0}]),
    ('COUNT(value) + COUNT(*) + 1 AS n', "", ' HAVING COUNT(value) + COUNT(*) = 0', [{"n": 1}]),
    ('SUM(value) AS total', "", "", [{"total": None}]),
    ('region, COUNT(value) AS n', ' GROUP BY region', ' HAVING COUNT(value) = 0', []),
])
async def test_aggregate_count_rollup_preserves_empty_input_value_and_rows(
    projection, grouping, having, expected,
):
    """Bug-11240: zero-on-empty belongs inside count SQL, before HAVING."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add")
        aggregate_id = await _seed_sales_aggregate(
            factory, schema, ids, grain=("region",), measure_name="value",
            statistics=("sum", "count"),
        )
        request = routes.ExecuteRequest(
            model_id=str(ids.root_model), protocol="jdbc",
            raw_query=f"SELECT {projection} FROM phase3orders WHERE region = 'ZZ'{grouping}{having}",
        )
        source = await _execute(factory, ids, principal=None,
                                request=request.model_copy(update={"force_route": "source"}))
        automatic = await _execute(factory, ids, principal=None, request=request)
        assert source.route_type == "source"
        assert automatic.route_type == "aggregate"
        assert automatic.aggregate_id == str(aggregate_id)
        assert source.rows == expected
        assert automatic.rows == source.rows
        assert len(automatic.rows) == len(expected)


async def test_aggregate_disjunctive_having_keeps_filter():
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", root_rows=[
            {"r": "UK", "v": 50}, {"r": "US", "v": 5},
        ])
        aggregate_id = await _seed_sales_aggregate(
            factory, schema, ids, grain=("region",), measure_name="value",
        )
        request = routes.ExecuteRequest(
            model_id=str(ids.root_model), protocol="jdbc",
            raw_query="SELECT region, SUM(value) AS total FROM phase3orders "
                      "WHERE region = 'UK' GROUP BY region "
                      "HAVING SUM(value) > 40 OR SUM(value) < 10",
        )
        source = await _execute(factory, ids, principal=None,
                                request=request.model_copy(update={"force_route": "source"}))
        automatic = await _execute(factory, ids, principal=None, request=request)
        assert source.rows == [{"region": "UK", "total": 50}]
        assert automatic.rows == source.rows
        assert automatic.route_type == "aggregate"
        assert automatic.aggregate_id == str(aggregate_id)


async def test_single_fact_receipt_read_recent_compare_real_postgres():
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add")
        response = await _execute(
            factory, ids,
            principal=_ADMIN_PRINCIPAL,
            request=_ordinary_request(ids),
        )
        assert response.rows == [{"value": Decimal("12.00")}]
        await _assert_receipt_read_recent_compare(factory, ids, response.receipt_id)


@pytest.mark.parametrize("prefer_alias,difference", [(False, "mandatory_population"), (True, "orientation")])
async def test_ordinary_query_is_answered_by_the_group_of_its_fact_table_not_an_alias_group(
    prefer_alias, difference,
):
    """Bug-11709 (owner decision): a measure belongs to its own fact table.

    The group that binds only a table alias of the fact carries none of its
    measures, so its different population is never a candidate: the
    ordinary query is answered exactly by the group that binds the fact.
    Inequivalent candidates are refused in test_phase3_fact_group_selection.
    """
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add")
        # Swap which group wins the UUID race so lowest-id / name cannot "fix" it.
        canonical_group = uuid.UUID(int=(2**128 - 1) if prefer_alias else 1)
        await _publish_inequivalent_root_alias_groups(
            factory,
            schema,
            ids,
            canonical_group=canonical_group,
            difference=difference,
        )
        response = await _execute(
            factory,
            ids,
            principal=None,
            request=_ordinary_request(ids),
        )
        assert response.rows == [{"value": Decimal("112.00")}]
        assert "phase3_orders_shipments" not in response.routed_sql


@pytest.mark.parametrize("prefer_alias", [False, True])
@pytest.mark.parametrize("apply_rls", [True])
async def test_ordinary_query_over_a_fact_and_its_alias_group_keeps_exact_answer(prefer_alias, apply_rls):
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add")
        # Exercise both proven-equivalent winners without putting a group ID
        # or saved calculation on the ordinary request.
        canonical_group = uuid.UUID(int=(2**128 - 1) if prefer_alias else 1)
        await _publish_root_table_alias(factory, ids, canonical_group=canonical_group)
        principal = _ADMIN_PRINCIPAL if apply_rls else None
        response = await _execute(factory, ids, principal=principal, request=_ordinary_request(ids))

        assert response.rows == [{"value": Decimal("12.00" if apply_rls else "112.00")}]
        assert response.columns == ["value"]
        assert response.route_type == "source"
        assert response.receipt_id
        assert response.security_rules_applied == ([str(ids.root_rule)] if apply_rls else [])
        assert response.routed_sql
        # Only the group that binds the fact table itself carries its measure
        # (Bug-11709), whichever group id sorts first.
        assert "phase3_orders_shipments" not in response.routed_sql


async def _structured_surfaces(factory, ids, *, measure: str) -> dict[str, object]:
    """The Excel add-in (/plugin/execute) and headless API (/headless/query)
    answers for one measure total, driven through their real handlers."""
    from src.api import headless, plugin

    async def tenant_db(_tenant):
        async with factory() as db:
            reset_request_pins()
            yield db
            await db.commit()

    user = _structured_user()
    answers: dict[str, object] = {}
    with pytest.MonkeyPatch.context() as patch:
        for module in (plugin, headless):
            patch.setattr(module, "get_tenant_db", tenant_db)
        patch.setattr(plugin, "check_rate_limit", AsyncMock(return_value=100))
        patch.setattr(headless, "_check_rate_limit", AsyncMock(return_value=100))
        routes._cache.clear()
        excel = await plugin.plugin_execute(
            plugin.PluginExecuteRequest(
                project_id=str(ids.project), model_id=str(ids.root_model), measures=[measure],
            ),
            Response(), current_user=user,
        )
        answers["plugin"] = excel.data
        routes._cache.clear()
        api = await headless.headless_query(
            headless.HeadlessQueryRequest(
                project_id=str(ids.project), model_id=str(ids.root_model), measures=[measure],
            ),
            Response(), current_user=user,
        )
        answers["headless"] = api.rows
    return answers


@pytest.mark.parametrize("prefer_alias", [True])
async def test_structured_clients_select_the_governed_fact_group_like_execute(prefer_alias):
    """Bug-10522: the Excel add-in and the headless API bind with deferred
    FactGroup selection and run the governed selection (persona, row-security
    ownership and population proof) that /execute runs, so the same question
    over two proven-equivalent groups gets /execute's answer under row security."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add")
        canonical_group = uuid.UUID(int=(2**128 - 1) if prefer_alias else 1)
        await _publish_root_table_alias(factory, ids, canonical_group=canonical_group)
        direct = await _execute(
            factory, ids,
            principal=_ADMIN_PRINCIPAL,
            request=_ordinary_request(ids),
        )
        assert direct.rows == [{"value": Decimal("12.00")}]
        answers = await _structured_surfaces(factory, ids, measure="value")
        for surface, rows in answers.items():
            assert len(rows) == 1, (surface, rows)
            assert Decimal(str(rows[0]["value"])) == Decimal("12.00"), (surface, rows)


async def test_composite_operand_on_a_group_binding_only_an_alias_of_its_fact_is_refused():
    """Bug-11709 (owner decision): a measure belongs to its own fact table.

    Once the operand's group reaches the root fact only through a table
    alias, that group no longer carries the root measure: the saved
    calculation is refused, never answered from the alias by column name.
    """
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add")
        alias_ids = await _publish_root_table_alias(factory, ids, explicit_measure_lineage=False)
        principal = _ADMIN_PRINCIPAL
        with pytest.raises(HTTPException) as error:
            await _execute(factory, ids, principal=principal, request=_request(ids))
        assert error.value.status_code == 422
        assert f"is outside fact group {ids.root_group}" in str(error.value.detail)

        async with factory() as db:
            canonical = await db.get(ModelTable, ids.root_table)
            binding = await db.get(FactGroupTableBinding, ids.root_binding)
            assert canonical is not None and canonical.alias_of_table_id is None
            assert binding is not None and binding.model_table_id == alias_ids.table


@pytest.mark.parametrize(
    ("limit", "offset"),
    [(None, 1)],
)
async def test_scalar_composite_parent_window_keeps_columns_and_receipt_truthful(
    limit,
    offset,
):
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add")
        response = await _execute(
            factory,
            ids,
            principal=None,
            request=_request(ids, limit=limit, offset=offset),
        )

        assert response.rows == []
        assert response.columns == ["combined_value"]
        assert response.rows_returned == 0
        assert response.truncated is False
        assert response.row_limit is None
        receipt = await _read_runtime_parent_receipt(response, ids)
        assert receipt.payload["request"]["limit"] == limit
        assert receipt.payload["request"]["offset"] == offset
        assert receipt.payload["observation"]["rows_returned"] == 0


async def test_scalar_composite_applies_current_rls_to_root_child():
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add")
        principal = _ADMIN_PRINCIPAL
        response = await _execute(factory, ids, principal=principal)

        # Root orders are filtered to EMEA (12); the other fact has no rule
        # (10), proving the result is governed per child rather than globally.
        assert response.rows == [{"combined_value": Decimal("22.00")}]
        assert response.security_rules_applied == [str(ids.root_rule)]


async def test_filtered_totals_pin_the_union_of_overlapping_composite_models(monkeypatch):
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="sum", operand_count=3, output_shape="row_aligned")
        async with factory() as db:
            recipe = await db.get(ProjectCrossModelRecipe, ids.recipe)
            home, payments, adjustments = recipe.semantic_program["operands"]
            for name, operation, other in (("c1", "sub", adjustments), ("c2", "add", payments)):
                operands = [{**item, "dimension_bindings": []} for item in (home, other)]
                recipe_id = uuid.uuid4()
                db.add(ProjectCrossModelRecipe(
                    id=recipe_id, project_id=ids.project, name=f"composite:{name}",
                    parameters=[], steps=[], semantic_program={
                        "kind": "composite_measure", "operands": operands,
                        "combine": {"op": operation, "args": [
                            {"ref": {"operand_id": item["id"], "measure_id": item["measure_ids"][0]}}
                            for item in operands
                        ]},
                        "output": {"shape": "measure", "alignment": [], "columns": [
                            {"name": name, "data_type": "numeric", "source": None},
                        ]},
                    },
                ))
                await db.flush()
                db.add(Measure(
                    id=uuid.uuid4(), model_id=ids.root_model, name=name, measure_type="composite",
                    data_type="numeric", default_agg="sum", semantic_program_id=recipe_id,
                ))
            await db.flush()
            version = await db.get(ModelVersion, ids.root_version)
            version.snapshot_json = await snapshot_model(ids.root_model, db)
            await db.commit()
        invalidate(ids.root_model)

        pins = {
            str(model): routes.ExpectedDeploymentBinding(
                model_id=str(model), deployed_version_id=str(version_id), deploy_epoch=1,
            )
            for model, version_id in (
                (ids.root_model, ids.root_version), (ids.other_model, ids.other_version),
                (ids.third_model, ids.third_version),
            )
        }
        user = CurrentUser(
            user_id="phase3-user", tenant_id=_TENANT, email=_USER,
            role="tenant_admin", roles=["tenant_admin"], raw_token="phase3-token",
        )
        for names in (["c1", "c2"], ["c2", "c1"]):
            columns = ", ".join(f"SUM({name}) AS {name}" for name in names)
            request = routes.ExecuteRequest(
                model_id=str(ids.root_model), protocol="jdbc", force_route="source",
                raw_query=f"SELECT {columns} FROM phase3orders WHERE shared_region = 101",
                expected_deployments=pins,
            )
            validated = await _validate(factory, ids, principal=_ADMIN_PRINCIPAL, request=request)
            assert validated.ok and validated.requested_measures == names
            async with factory() as db:
                reset_request_pins()
                explained = await routes._handle_explain(
                    request, db, principal=_ADMIN_PRINCIPAL, current_user=user,
                )
            assert [(step["measure"], step["route_type"]) for step in explained.composition_steps] == [
                (name, "composite") for name in names
            ]
            answer = await _execute(factory, ids, principal=_ADMIN_PRINCIPAL, request=request)
            assert answer.columns == names
            assert answer.rows == [{"c1": Decimal("7"), "c2": Decimal("15")}]

        # The last total alone needs adjustments. Its refusal must precede even the first total.
        child = AsyncMock(wraps=qr_query_execution._handle_execute)
        monkeypatch.setattr(qr_query_execution, "_handle_execute", child)
        last = str(ids.third_model)
        extra = str(uuid.uuid4())
        for invalid in (
            {key: value for key, value in pins.items() if key != last},
            {**pins, extra: pins[last].model_copy(update={"model_id": extra})},
            {**pins, last: pins[last].model_copy(update={"deploy_epoch": 2})},
            {**pins, last: pins[last].model_copy(update={"deployed_version_id": str(uuid.uuid4())})},
        ):
            bad = request.model_copy(update={"expected_deployments": invalid})
            with pytest.raises(HTTPException) as refusal:
                await _execute(factory, ids, principal=_ADMIN_PRINCIPAL, request=bad)
            assert refusal.value.status_code == 422
            assert refusal.value.detail["error_type"] == "composed_query_unsupported"
            child.assert_not_awaited()


async def test_home_measure_with_only_foreign_operands_returns_governed_ratio():
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="sum", operand_count=3)
        home_measure_id = await _add_foreign_home_measure(factory, ids)
        request = routes.ExecuteRequest(
            model_id=str(ids.root_model),
            raw_query='SELECT SUM("payback") AS "payback" FROM "phase3orders"',
            protocol="jdbc",
            force_route="source",
            expected_deployments={
                str(model_id): routes.ExpectedDeploymentBinding(
                    model_id=str(model_id),
                    deployed_version_id=str(version_id), deploy_epoch=1,
                )
                for model_id, version_id in (
                    (ids.root_model, ids.root_version),
                    (ids.other_model, ids.other_version),
                    (ids.third_model, ids.third_version),
                )
            },
        )
        response = await _execute(factory, ids, principal=None, request=request)
        assert response.rows == [{"payback": Decimal("2.00")}]
        async with factory() as db:
            home_snapshot = (await db.get(ModelVersion, ids.root_version)).snapshot_json
            assert home_snapshot["semantic_programs"][0]["id"] == str(ids.recipe)
        runtime_engine = create_async_engine(_RUNTIME_URL, future=True)
        runtime_factory = async_sessionmaker(runtime_engine, expire_on_commit=False)
        try:
            receipt = await read_execution_receipt(
                uuid.UUID(response.receipt_id), tenant_id=_TENANT,
                project_id=ids.project, model_id=ids.root_model,
                session_factory=runtime_factory,
            )
            assert receipt.payload["binding"]["measures"][0]["id"] == str(home_measure_id)
            assert receipt.payload["binding"]["composite_definition_hash"]
            assert {child["model_id"] for child in receipt.payload["children"]} == {
                str(ids.other_model), str(ids.third_model),
            }
        finally:
            await runtime_engine.dispose()
        await _assert_receipt_read_recent_compare(factory, ids, response.receipt_id)


async def test_kpi_jobs_bind_and_execute_only_the_composites_published_operands(monkeypatch):
    """Scheduled snapshots and post-deploy re-evaluation share these router routes."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="sum", operand_count=3)
        home_measure_id = await _add_foreign_home_measure(factory, ids)
        unrelated_model = uuid.uuid4()
        async with factory.begin() as db:
            for model_id in (ids.root_model, ids.other_model, ids.third_model):
                (await db.get(Model, model_id)).require_persona = True
            db.add_all([
                Model(
                    id=unrelated_model, project_id=ids.project,
                    slug="unrelated", display_name="Unrelated", seed="unrelated",
                    require_persona=True,
                ),
                UserAccessBinding(
                    user_identity="phase3-user", role="viewer", project_id=ids.project,
                ),
                Persona(
                    model_id=ids.root_model, slug="reader", name="Reader",
                    audience_roles=["member"], included_measure_ids=[str(home_measure_id)],
                ),
                RowSecurityRule(
                    model_id=ids.other_model, name="Published payment rows",
                    dimension_path="region", rule_type="role_predicate",
                    predicate_expression="in('region', 'EMEA')",
                    applies_to_roles=["*"], is_enabled=True,
                ),
            ])

        async def tenant_db(tenant_id):
            assert tenant_id == _TENANT
            reset_request_pins()
            async with factory() as db:
                yield db

        monkeypatch.setattr(routes._owner_db_session, "get_tenant_db", tenant_db)
        app = FastAPI()
        app.include_router(routes.router)
        token = create_service_access_token(
            principal=KPI_SNAPSHOT_PRINCIPAL, tenant_id=_TENANT,
            role=KPI_EVALUATOR_ROLE, kpi_model_id=ids.root_model,
        )
        headers = {"Authorization": f"Bearer {token}", **internal_request_headers()}
        sql = 'SELECT SUM("payback") AS "payback" FROM "phase3orders"'
        query = {
            "model_id": str(ids.root_model), "client_kind": "kpi",
            "protocol": "jdbc", "raw_query": sql,
        }
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            explained = await client.post("/explain/batch", headers=headers, json={
                "model_id": query["model_id"], "client_kind": "kpi",
                "statements": [sql], "require_verdicts": True,
            })
            assert explained.status_code == 200, explained.text
            assert explained.json()["verdicts"] == [True], explained.text

            executed = await client.post("/execute", headers=headers, json=query)
            assert executed.status_code == 200, executed.text
            assert Decimal(str(executed.json()["rows"][0]["payback"])) == Decimal("0.6")

            for model_id, slug in ((ids.other_model, "phase3payments"), (unrelated_model, "unrelated")):
                foreign = await client.post("/execute", headers=headers, json={
                    **query, "model_id": str(model_id),
                    "raw_query": f'SELECT SUM("value") FROM "{slug}"',
                })
                assert foreign.status_code == 403, foreign.text
                assert foreign.json()["detail"] == "Model not in KPI service scope"

            app.dependency_overrides[get_current_user] = lambda: CurrentUser(
                user_id="phase3-user", tenant_id=_TENANT, email=_USER,
                role="member", roles=["member"],
            )
            unmatched = await client.post("/execute", json=query)
            assert unmatched.status_code == 403, unmatched.text
            assert unmatched.json()["detail"]["error_code"] == "PERSONA_ASSIGNMENT_REQUIRED"


async def test_home_measure_with_only_foreign_operands_aligns_selected_shared_field():
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(
            factory, schema, operator="sum", operand_count=3,
            output_shape="row_aligned",
        )
        await _add_foreign_home_measure(factory, ids)
        response = await _execute(
            factory, ids, principal=None,
            request=routes.ExecuteRequest(
                model_id=str(ids.root_model),
                raw_query=(
                    'SELECT "shared_region", SUM("payback") AS "payback" '
                    'FROM "phase3orders" GROUP BY "shared_region"'
                ),
                protocol="jdbc", force_route="source",
            ),
        )
        assert {row["shared_region"]: row["payback"] for row in response.rows} == {
            101: Decimal("0.6"), 202: None, 303: None,
        }
        read = await _assert_receipt_read_recent_compare(factory, ids, response.receipt_id)
        assert read.payload["binding"]["output"]["shape"] == "row_aligned"


async def test_unquoted_foreign_grouped_receipt_read_reproduces_live_shape():
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(
            factory, schema, operator="sum", operand_count=3,
            output_shape="row_aligned",
        )
        await _add_foreign_home_measure(factory, ids)
        response = await _execute(
            factory, ids, principal=None,
            request=routes.ExecuteRequest(
                model_id=str(ids.root_model), protocol="jdbc", force_route="source",
                raw_query=(
                    "SELECT shared_region, SUM(payback) AS payback "
                    "FROM phase3orders GROUP BY shared_region ORDER BY shared_region"
                ),
            ),
        )
        read = await _assert_receipt_read_recent_compare(factory, ids, response.receipt_id)
        assert read.payload["binding"]["output"]["shape"] == "row_aligned"


async def test_foreign_row_aligned_total_receipt_read_recent_compare_real_postgres():
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(
            factory, schema, operator="sum", operand_count=3,
            output_shape="row_aligned",
        )
        await _add_foreign_home_measure(factory, ids)
        response = await _execute(
            factory, ids, principal=None,
            request=routes.ExecuteRequest(
                model_id=str(ids.root_model), protocol="jdbc", force_route="source",
                raw_query="SELECT SUM(payback) FROM phase3orders",
            ),
        )
        read = await _assert_receipt_read_recent_compare(factory, ids, response.receipt_id)
        assert read.payload["binding"]["measures"]
        assert len(read.payload["children"]) == 2


async def test_foreign_composite_uses_qualified_local_dimension_binding():
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="sum", operand_count=3, output_shape="row_aligned")
        await _add_foreign_home_measure(factory, ids)
        catalog = f"{_TENANT}__phase3-composite__phase3payments"
        response = await _execute(
            factory, ids, principal=None,
            request=routes.ExecuteRequest(
                model_id=str(ids.root_model), protocol="jdbc", force_route="source",
                raw_query=(
                    f'SELECT {catalog}.budget_region_code, SUM("payback") AS "payback" '
                    f'FROM "phase3orders" GROUP BY {catalog}.budget_region_code'
                ),
            ),
        )
        assert response.columns == ["budget_region_code", "payback"]
        assert {row["budget_region_code"]: row["payback"] for row in response.rows} == {
            101: Decimal("0.6"), 202: None, 303: None,
        }
        await _assert_receipt_read_recent_compare(factory, ids, response.receipt_id)
        with pytest.raises(HTTPException) as unqualified:
            await _execute(
                factory, ids, principal=None,
                request=routes.ExecuteRequest(
                    model_id=str(ids.root_model), protocol="jdbc", force_route="source",
                    raw_query=(
                        'SELECT "budget_region_code", SUM("payback") AS "payback" '
                        'FROM "phase3orders" GROUP BY "budget_region_code"'
                    ),
                ),
            )
        assert unqualified.value.status_code == 422


async def test_combined_query_uses_qualified_local_dimension_binding():
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed_same_model_sales_budget(factory, schema)
        await _clear_published_semantic_programs(factory, ids)
        catalog = f"{_TENANT}__phase3-composite__phase3orders"
        response = await _execute(
            factory, ids, principal=_ADMIN_PRINCIPAL,
            request=routes.ExecuteRequest(
                model_id=str(ids.root_model), protocol="jdbc", force_route="source",
                raw_query=(
                    f'SELECT "{catalog}"."sales_region_key", '
                    'SUM("actual_sales") AS "actual_sales", SUM("budget") AS "budget" '
                    f'FROM "phase3orders" GROUP BY "{catalog}"."sales_region_key"'
                ),
            ),
        )
        assert response.columns == ["sales_region_key", "actual_sales", "budget"]
        assert {row["sales_region_key"]: row["actual_sales"] for row in response.rows} == {
            101: Decimal("12.00"), 202: Decimal("100.00"),
        }
        persona_id = await _create_same_model_restricted_persona(factory, ids)
        async with factory() as db:
            persona = await db.get(Persona, persona_id)
            assert persona is not None
            persona.included_dimension_ids = [
                dimension_id for dimension_id in persona.included_dimension_ids
                if dimension_id != str(ids.root_dimension)
            ]
            await db.commit()
        async with factory() as db:
            persona = await db.get(Persona, persona_id)
            current_user = CurrentUser(
                user_id="phase3-user", tenant_id=_TENANT, email=_USER,
                role="member", roles=["member"], raw_token="phase3-token",
            )
            scope = dict(
                principal=Principal(user_identity=_USER, roles=frozenset({"member"})),
                current_user=current_user, persona_id=str(persona_id), persona=persona,
            )
            outcomes = []
            for field in ("sales_region_key", "absent_region_key"):
                request = routes.ExecuteRequest(
                    model_id=str(ids.root_model), protocol="jdbc", force_route="source",
                    persona_id=str(persona_id),
                    raw_query=(
                        f'SELECT "{catalog}"."{field}", '
                        'SUM("actual_sales") AS "actual_sales", SUM("budget") AS "budget" '
                        f'FROM "phase3orders" GROUP BY "{catalog}"."{field}"'
                    ),
                )
                with pytest.raises(HTTPException) as executed:
                    await routes._handle_execute(
                        request.model_copy(deep=True), db, user_identity=_USER,
                        service_scope_verified=True, tenant_id=_TENANT, **scope,
                    )
                with pytest.raises(HTTPException) as explained:
                    await routes._handle_explain(request.model_copy(deep=True), db, **scope)
                validated = await routes._handle_validate(request, db, **scope)
                assert not validated.ok
                outcomes.append((
                    executed.value.status_code, executed.value.detail,
                    explained.value.status_code, explained.value.detail, validated.errors,
                ))
            assert outcomes[0] == outcomes[1]


async def test_foreign_composite_discovery_and_execution_require_each_persona_bind(monkeypatch):
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="sum", operand_count=3)
        home_id = await _add_foreign_home_measure(factory, ids)
        home_persona_id, other_persona_id, narrow_id, denied_id, third_persona_id = [
            uuid.uuid4() for _ in range(5)
        ]
        async with factory() as db:
            db.add_all([
                UserAccessBinding(
                    user_identity="phase3-user", role="viewer", project_id=ids.project, model_id=None,
                ),
                UserAccessBinding(
                    user_identity="phase3-user", role="modeler", project_id=ids.project, model_id=ids.other_model,
                ),
            ])
            for persona_id, model_id, allowed, audience, filters in (
                (home_persona_id, ids.root_model, home_id, ["member"], {}),
                (other_persona_id, ids.other_model, ids.other_measure, ["member"], {}),
                (narrow_id, ids.other_model, ids.other_measure, ["manager"], {str(ids.other_dimension): {"eq": "EMEA"}}),
                (denied_id, ids.third_model, uuid.uuid4(), ["member"], {}),
                (third_persona_id, ids.third_model, ids.third_measure, ["member"], {}),
            ):
                db.add(Persona(
                    id=persona_id, model_id=model_id,
                    name=f"persona-{persona_id}", slug=f"persona-{persona_id}",
                    audience_roles=audience, included_measure_ids=[str(allowed)],
                    included_dimension_ids=[], included_hierarchy_ids=[],
                    default_filters=filters, bypass_row_security=False,
                ))
            await db.commit()

        user = CurrentUser(
            user_id="phase3-user", tenant_id=_TENANT, email=_USER,
            role="member", roles=["member"], raw_token="phase3-token",
        )
        principal = Principal(user_identity=_USER, roles=frozenset({"member"}))
        request = routes.ExecuteRequest(
            model_id=str(ids.root_model), protocol="jdbc", force_route="source",
            persona_id=str(home_persona_id),
            raw_query='SELECT SUM("payback") AS "payback" FROM "phase3orders"',
        )

        async def tenant_db(_tenant):
            async with factory() as db:
                reset_request_pins()
                yield db

        monkeypatch.setattr("shared.db.session.get_tenant_db", tenant_db)

        async def discover(choices=None, *, include=True):
            return await routes.model_field_surface(
                str(ids.root_model), current_user=user, persona_id=str(home_persona_id),
                expected_deployed_version_id=str(ids.root_version),
                model_persona=[f"{model}:{persona}" for model, persona in (choices or {}).items()],
                include_composite_operands=include,
            )

        async def run(choices=None):
            async with factory() as db:
                reset_request_pins()
                response = await routes._handle_execute(
                    request.model_copy(update={"model_personas": choices}), db,
                    user_identity=_USER, principal=principal, current_user=user,
                    service_scope_verified=True, persona_id=str(home_persona_id),
                    persona=await db.get(Persona, home_persona_id), tenant_id=_TENANT,
                )
                await db.commit()
                return response.rows

        surface = await discover()
        assert str(home_id) not in surface.measures
        assert surface.composite_operand_models == {
            str(home_id): sorted([str(ids.other_model), str(ids.third_model)]),
        }
        assert not (await discover(include=False)).composite_operand_models
        with pytest.raises(HTTPException, match="multiple personas"):
            await run()

        third_choice = {str(ids.third_model): str(third_persona_id)}
        full_choice = {**third_choice, str(ids.other_model): str(narrow_id)}
        stale_choice = {**third_choice, str(ids.other_model): str(uuid.uuid4())}
        stale = await discover(stale_choice)
        assert str(home_id) not in stale.measures
        assert stale.composite_operand_models == surface.composite_operand_models
        assert str(home_id) in (await discover(full_choice)).measures
        assert await run(third_choice) == [{"payback": Decimal("2.00")}]
        assert await run(full_choice) == [{"payback": Decimal("0.60")}]

        async with factory() as db:
            home_persona = await db.get(Persona, home_persona_id)
            home_persona.included_measure_ids = [str(ids.root_measure)]
            await db.commit()
        withheld_home = await discover(full_choice)
        assert str(home_id) not in withheld_home.measures
        assert not withheld_home.composite_operand_models

        async with factory() as db:
            home_persona = await db.get(Persona, home_persona_id)
            home_persona.included_measure_ids = [str(home_id)]
            await db.execute(delete(UserAccessBinding).where(
                UserAccessBinding.project_id == ids.project, UserAccessBinding.model_id.is_(None),
            ))
            db.add(UserAccessBinding(
                user_identity="phase3-user", role="viewer", project_id=ids.project, model_id=ids.root_model,
            ))
            await db.commit()
        withheld_operand = await discover(full_choice)
        assert str(home_id) not in withheld_operand.measures
        assert not withheld_operand.composite_operand_models


@pytest.mark.parametrize("operator", ["add", "min"])
async def test_scalar_composite_propagates_real_null_operand(operator):
    async with _isolated_catalog() as (factory, schema):
        # The root child is governed by the EMEA RLS rule.  With only an APAC
        # source row, its aggregate is a genuine PostgreSQL NULL, while the
        # unrestricted second child still returns 10.  The production combine
        # SQL must preserve NULL propagation rather than converting it in
        # Python.
        ids = await _seed(
            factory,
            schema,
            operator=operator,
            root_rows=[{"r": "APAC", "v": Decimal("100.00")}],
        )
        principal = _ADMIN_PRINCIPAL
        response = await _execute(factory, ids, principal=principal)

        assert response.rows == [{"combined_value": None}]
        assert response.columns == ["combined_value"]
        assert response.route_type == "composite"
        assert response.receipt_id
        assert response.rows[0]["combined_value"] is None


async def test_scalar_composite_executes_nested_decimal_expression():
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(
            factory,
            schema,
            operator="add",
            output_shape="measure",
            operand_count=3,
            combine_expression=lambda ids: {
                "op": "mul",
                "args": [
                    {
                        "op": "add",
                        "args": [
                            {
                                "ref": {
                                    "operand_id": str(ids.root_operand),
                                    "measure_id": str(ids.root_measure),
                                }
                            },
                            {
                                "ref": {
                                    "operand_id": str(ids.other_operand),
                                    "measure_id": str(ids.other_measure),
                                }
                            },
                        ],
                    },
                    {
                        "ref": {
                            "operand_id": str(ids.third_operand),
                            "measure_id": str(ids.third_measure),
                        }
                    },
                ],
            },
            third_rows=[{"r": "EMEA", "v": Decimal("5.00")}],
        )
        response = await _execute(factory, ids, principal=None)

        assert response.rows == [{"combined_value": Decimal("610.00")}]
        assert response.columns == ["combined_value"]
        assert response.column_roles == {"combined_value": "measure"}
        assert response.route_type == "composite"
        assert response.receipt_id


async def test_row_aligned_composite_rounds_absolute_percentages_with_a_zero_budget_branch():
    def combine(ids):
        actual = {"ref": {"operand_id": str(ids.root_operand), "measure_id": str(ids.root_measure)}}
        budget = {"ref": {"operand_id": str(ids.other_operand), "measure_id": str(ids.other_measure)}}
        difference = {"op": "sub", "args": [budget, actual]}
        percent = {"op": "mul", "args": [
            {"op": "div", "args": [{"op": "abs", "args": [difference]}, budget]},
            {"const": 100},
        ]}
        nonzero = {"op": "not", "args": [{"op": "eq", "args": [budget, {"const": 0}]}]}
        return {"op": "if", "args": [
            nonzero, {"op": "round", "args": [percent, {"const": "2"}]}, {"const": -1},
        ]}

    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(
            factory, schema, operator="add", output_shape="row_aligned",
            combine_expression=combine,
            other_rows=[{"r": 101, "v": 0}, {"r": 202, "v": 7}, {"r": 303, "v": 9}],
        )
        response = await _execute(factory, ids, principal=None)

        assert response.route_type == "composite"
        assert response.receipt_id
        assert sorted(response.rows, key=lambda row: row["shared_region"]) == [
            {"shared_region": 101, "combined_value": Decimal("-1")},
            {"shared_region": 202, "combined_value": Decimal("1328.57")},
            {"shared_region": 303, "combined_value": None},
        ]


async def test_row_aligned_composite_evaluates_compound_conditions_with_null_operands():
    def combine(ids):
        actual = {"ref": {"operand_id": str(ids.root_operand), "measure_id": str(ids.root_measure)}}
        budget = {"ref": {"operand_id": str(ids.other_operand), "measure_id": str(ids.other_measure)}}
        qualifying_budget = {"op": "or", "args": [
            {"op": "ge", "args": [budget, {"const": 7}]},
            {"op": "lt", "args": [budget, {"const": 0}]},
        ]}
        eligible = {"op": "and", "args": [
            {"op": "gt", "args": [actual, {"const": 10}]}, qualifying_budget,
        ]}
        return {"op": "if", "args": [
            {"op": "not", "args": [eligible]}, {"const": -1}, {"const": 1},
        ]}

    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(
            factory, schema, operator="add", output_shape="row_aligned",
            combine_expression=combine,
            root_rows=[{"r": 101, "v": 12}, {"r": 202, "v": 100}, {"r": 404, "v": 20}, {"r": 505, "v": 10}],
            other_rows=[{"r": 101, "v": 3}, {"r": 202, "v": 7}, {"r": 303, "v": 9}, {"r": 404, "v": -2}, {"r": 505, "v": 9}],
        )
        response = await _execute(factory, ids, principal=None)

        assert response.route_type == "composite"
        assert sorted(response.rows, key=lambda row: row["shared_region"]) == [
            {"shared_region": 101, "combined_value": Decimal("-1")},
            {"shared_region": 202, "combined_value": Decimal("1")},
            {"shared_region": 303, "combined_value": Decimal("1")},
            {"shared_region": 404, "combined_value": Decimal("1")},
            {"shared_region": 505, "combined_value": Decimal("-1")},
        ]


async def test_scalar_composite_returns_null_for_real_zero_denominator():
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(
            factory,
            schema,
            operator="div",
            other_rows=[
                {"r": "EMEA", "v": Decimal("-3.00")},
                {"r": "APAC", "v": Decimal("3.00")},
            ],
        )
        response = await _execute(factory, ids, principal=None)

        # The second source aggregate is exactly numeric zero.  PostgreSQL's
        # declared CASE guard must return NULL rather than Infinity/NaN or a
        # Python-side fallback.
        assert response.rows == [{"combined_value": None}]
        assert response.columns == ["combined_value"]
        assert response.route_type == "composite"
        assert response.receipt_id


async def test_scalar_composite_cls_denies_referenced_measure_before_staging():
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add")
        await _enable_root_cls(factory, ids)
        principal = Principal(user_identity=_USER, roles=frozenset({"member"}))

        with pytest.raises(HTTPException) as denied:
            await _execute(factory, ids, principal=principal, role="member")

        assert denied.value.status_code == 403
        assert denied.value.detail["error_code"] == "OBJECT_NOT_AVAILABLE"
        # Preparation/CLS authorization fails before either child observation,
        # so no runtime generation or staged relation can exist for this
        # project's denied request.  Scope by project_id so xdist workers
        # sharing the tenant namespace cannot observe each other's live gens.
        runtime_engine = create_async_engine(_RUNTIME_URL, future=True)
        runtime_factory = async_sessionmaker(runtime_engine, expire_on_commit=False)
        try:
            async with runtime_factory() as runtime_db:
                generations = list(
                    (
                        await runtime_db.execute(
                            select(WorkareaGeneration).where(
                                WorkareaGeneration.tenant_id == _TENANT,
                                WorkareaGeneration.project_id == ids.project,
                                WorkareaGeneration.state != "RETIRED",
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
            assert generations == []
        finally:
            await runtime_engine.dispose()


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        (None, Decimal("112.00")),
        ({"const": 1.25}, Decimal("1.25")),
        ({"const": "9007199254740993"}, Decimal("9007199254740993")),
        ({"const": "-1.234567890123456789e-8"}, Decimal("-1.234567890123456789e-8")),
    ],
    ids=("reference", "legacy-number", "exact-integer", "exact-fraction"),
)
async def test_measure_composite_leaf_returns_one_typed_value(expression, expected):
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(
            factory,
            schema,
            operator="add",
            output_shape="measure",
            operand_count=1,
            combine_expression=expression,
        )
        response = await _execute(factory, ids, principal=None)

        assert response.rows == [{"combined_value": expected}]
        assert response.columns == ["combined_value"]
        assert response.route_type == "composite"
        assert response.receipt_id
        runtime_engine = create_async_engine(_RUNTIME_URL, future=True)
        runtime_factory = async_sessionmaker(runtime_engine, expire_on_commit=False)
        try:
            receipt = await read_execution_receipt(
                uuid.UUID(response.receipt_id),
                tenant_id=_TENANT,
                project_id=ids.project,
                model_id=ids.root_model,
                session_factory=runtime_factory,
            )
            assert receipt is not None
            assert receipt.payload["binding"]["output"]["shape"] == "measure"
            assert receipt.payload["binding"]["measures"][0]["id"] == str(ids.home_measure)
            assert receipt.payload["binding"]["output"]["columns"][0]["source"] is None
            assert len(receipt.payload["children"]) == 1
            assert receipt.payload["children"][0]["measure_id"] == str(ids.root_measure)
        finally:
            await runtime_engine.dispose()


_AUTHOR_MEASURE_PROCESS = """
import asyncio
import os
import sys

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.api import measures
from src.auth.middleware import CurrentUser, get_current_user


async def main():
    schema, tenant, method, path = sys.argv[1:]
    engine = create_async_engine(
        os.environ["TESSALLITE_PHASE3_COMPOSITE_DB_URL"],
        connect_args={"server_settings": {"search_path": schema}},
    )
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def tenant_db(_tenant_id):
        async with factory() as db:
            yield db

    measures.get_tenant_db = tenant_db
    app = FastAPI()
    app.include_router(measures.router, prefix="/api/v1")
    app.dependency_overrides[get_current_user] = lambda: CurrentUser(
        user_id="modeller", email="modeller@example.test", tenant_id=tenant, role="tenant_admin",
    )
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://model-service.test") as client:
            response = await client.request(
                method, path, content=sys.stdin.buffer.read(), headers={"Content-Type": "application/json"},
            )
        assert response.status_code == (201 if method == "POST" else 200), response.text
        print(response.json()["id"])
    finally:
        await engine.dispose()


asyncio.run(main())
"""


async def test_raw_json_composite_decimal_is_exact_after_create_and_update():
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", output_shape="measure", operand_count=1)
        path = f"/api/v1/projects/{ids.project}/models/{ids.root_model}/measures"
        model_service = Path(__file__).resolve().parents[3] / "model-service"
        operands = json.dumps([{
            "id": str(ids.root_operand), "model_id": str(ids.root_model),
            "fact_group_id": str(ids.root_group), "measure_id": str(ids.root_measure),
        }])
        exact = "1.234567890123456789"

        async def author(method, endpoint, raw_body):
            process = await asyncio.create_subprocess_exec(
                sys.executable, "-c", _AUTHOR_MEASURE_PROCESS, schema, _TENANT, method, endpoint,
                cwd=model_service, env={**os.environ, "PYTHONPATH": str(model_service.parents[1])},
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await process.communicate(raw_body.encode())
            assert process.returncode == 0, stderr.decode().replace(_CATALOG_URL, "<protected DSN>")
            return uuid.UUID(stdout.decode().strip())

        async def assert_stored_and_served(measure_id, expected_combine):
            async with factory() as db:
                measure = await db.get(Measure, measure_id)
                recipe = await db.get(ProjectCrossModelRecipe, measure.semantic_program_id)
                assert recipe.semantic_program["combine"] == expected_combine
                version = await db.get(ModelVersion, ids.root_version)
                version.snapshot_json = await snapshot_model(ids.root_model, db)
                await db.commit()
            invalidate(ids.root_model)
            request = _request(ids).model_copy(update={
                "raw_query": 'SELECT SUM("precise_value") AS "precise_value" FROM "phase3orders"',
            })
            response = await _execute(factory, ids, principal=None, request=request)
            assert response.rows == [{"precise_value": Decimal(exact)}]
            assert response.route_type == "composite"

        literal = f'{{"const":{exact}}}'
        measure_id = await author("POST", path, (
            '{"name":"precise_value","measure_type":"composite",'
            f'"composite_program":{{"operands":{operands},"combine":{literal}}}}}'
        ))
        await assert_stored_and_served(measure_id, {"const": exact})

        await author("PATCH", f"{path}/{measure_id}", (
            f'{{"composite_program":{{"operands":{operands},'
            f'"combine":{{"op":"abs","args":[{literal}]}}}}}}'
        ))
        await assert_stored_and_served(measure_id, {"op": "abs", "args": [{"const": exact}]})


async def test_measure_composite_three_operand_sum_returns_known_answer():
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(
            factory,
            schema,
            operator="sum",
            output_shape="measure",
            operand_count=3,
            third_rows=[{"r": "EMEA", "v": Decimal("5.00")}],
        )
        response = await _execute(factory, ids, principal=None)

        assert response.rows == [{"combined_value": Decimal("127.00")}]
        assert response.columns == ["combined_value"]
        assert response.route_type == "composite"
        assert response.receipt_id
        runtime_engine = create_async_engine(_RUNTIME_URL, future=True)
        runtime_factory = async_sessionmaker(runtime_engine, expire_on_commit=False)
        try:
            receipt = await read_execution_receipt(
                uuid.UUID(response.receipt_id),
                tenant_id=_TENANT,
                project_id=ids.project,
                model_id=ids.root_model,
                session_factory=runtime_factory,
            )
            assert receipt is not None
            assert receipt.payload["binding"]["output"]["shape"] == "measure"
            assert len(receipt.payload["children"]) == 3
            assert len(receipt.payload["observation"]["generations"]) == 3
        finally:
            await runtime_engine.dispose()


async def _read_runtime_parent_receipt(
    response: routes.ExecuteResponse,
    ids: SimpleNamespace,
):
    runtime_engine = create_async_engine(_RUNTIME_URL, future=True)
    runtime_factory = async_sessionmaker(runtime_engine, expire_on_commit=False)
    try:
        receipt = await read_execution_receipt(
            uuid.UUID(response.receipt_id),
            tenant_id=_TENANT,
            project_id=ids.project,
            model_id=ids.root_model,
            session_factory=runtime_factory,
        )
        assert receipt is not None
        return receipt
    finally:
        await runtime_engine.dispose()


async def _published_runtime_generations(
    ids: SimpleNamespace, *, kind: str = "operand",
) -> list[WorkareaGeneration]:
    runtime_engine = create_async_engine(_RUNTIME_URL, future=True)
    runtime_factory = async_sessionmaker(runtime_engine, expire_on_commit=False)
    try:
        async with runtime_factory() as runtime_db:
            return list(
                (
                    await runtime_db.execute(
                        select(WorkareaGeneration).where(
                            WorkareaGeneration.tenant_id == _TENANT,
                            WorkareaGeneration.project_id == ids.project,
                            WorkareaGeneration.state == "PUBLISHED",
                            WorkareaGeneration.relation_kind == kind,
                        )
                    )
                )
                .scalars()
                .all()
            )
    finally:
        await runtime_engine.dispose()


async def test_row_aligned_composite_uses_conformed_identity_and_publishes_operands():
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(
            factory,
            schema,
            operator="add",
            output_shape="row_aligned",
            root_compatibility="rollup",
        )
        response = await _execute(factory, ids, principal=None)

        assert response.route_type == "composite"
        assert response.columns == ["shared_region", "combined_value"]
        assert response.model_dump(mode="json")["column_types"] == {"shared_region": "integer"}
        assert response.model_dump(mode="json")["column_roles"] == {
            "shared_region": "dimension", "combined_value": "measure",
        }
        assert sorted(response.rows, key=lambda row: row["shared_region"]) == [
            {
                "shared_region": 101,
                "combined_value": Decimal("15.00"),
            },
            {
                "shared_region": 202,
                "combined_value": Decimal("107.00"),
            },
            {
                "shared_region": 303,
                "combined_value": None,
            },
        ]
        assert response.rows_returned == 3
        assert response.truncated is False
        assert response.row_limit is None

        receipt = await _read_runtime_parent_receipt(response, ids)
        payload = receipt.payload
        assert payload["route"]["type"] == "composite"
        assert payload["binding"]["output"] == {
            "shape": "row_aligned",
            "columns": [{
                "name": "combined_value",
                "data_type": "NUMERIC",
                "source": None,
            }],
            "alignment": [{
                "conformed_dimension_id": str(ids.conformed_region),
                "grain_rank": 0,
                "semantic_key": "shared_region",
                "data_type": "INTEGER",
            }],
        }
        operands = payload["binding"]["operands"]
        assert len(operands) == 2
        assert {
            item["canonical_description"]["alignment"][0]["conformed_dimension_id"]
            for item in operands
        } == {str(ids.conformed_region)}
        assert {
            item["canonical_description"]["alignment"][0]["semantic_key"]
            for item in operands
        } == {"shared_region"}
        assert {
            item["canonical_description"]["alignment"][0]["compatibility"]
            for item in operands
        } == {"exact"}
        assert all(
            len(item["canonical_description"]["query_fingerprint"]) == 64
            for item in operands
        )
        assert all(len(item["operand_hash"]) == 64 for item in operands)
        assert len({item["operand_hash"] for item in operands}) == 2
        assert [
            child["payload"]["request"]["limit"]
            for child in payload["children"]
        ] == [None, None]
        assert payload["observation"]["rows_returned"] == 3
        assert len(payload["observation"]["child_steps"]) == 2
        assert len(payload["observation"]["generations"]) == 2

        generations = await _published_runtime_generations(ids)
        assert len(generations) == 2
        assert {generation.receipt_id for generation in generations} == {
            uuid.UUID(response.receipt_id)
        }
        assert sorted(generation.row_count for generation in generations) == [2, 3]
        assert all(generation.state == "PUBLISHED" for generation in generations)
        assert all("temp" not in generation.relation_name.casefold() for generation in generations)


async def test_row_aligned_nonconformed_operand_returns_and_records_null():
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(
            factory,
            schema,
            operator="add",
            output_shape="row_aligned",
            other_program_conformed=False,
        )

        response = await _execute(factory, ids, principal=None)

        assert response.route_type == "composite"
        assert response.columns == ["shared_region", "combined_value"]
        assert sorted(response.rows, key=lambda row: row["shared_region"]) == [
            {"shared_region": 101, "combined_value": None},
            {"shared_region": 202, "combined_value": None},
        ]

        receipt = await _read_runtime_parent_receipt(response, ids)
        payload = receipt.payload
        assert len(payload["children"]) == 1
        assert payload["children"][0]["operand_index"] == 0
        assert len(payload["observation"]["generations"]) == 1
        assert payload["observation"]["non_conformed_operands"] == [{
            "operand_index": 1,
            "operand_ids": [str(ids.other_operand)],
            "model_id": str(ids.other_model),
            "fact_group_id": str(ids.other_group),
            "measure_id": str(ids.other_measure),
            "persona_id": None,
            "operand_hash": payload["binding"]["operands"][1]["operand_hash"],
            "reason": "NON_CONFORMED_OPERAND",
        }]



async def _clear_published_semantic_programs(factory, ids: SimpleNamespace) -> None:
    """Remove published recipes from the deployed snapshot for no-SP proof."""
    async with factory() as db:
        root_version = await db.get(ModelVersion, ids.root_version)
        recipe = await db.get(ProjectCrossModelRecipe, ids.recipe)
        assert root_version is not None
        assert recipe is not None
        snapshot = dict(root_version.snapshot_json or {})
        snapshot["semantic_programs"] = []
        root_version.snapshot_json = snapshot
        recipe.semantic_program = None
        await db.commit()
    invalidate(ids.root_model)


async def test_same_model_drill_across_serves_a_linked_fact_group_exactly():
    """Lane 3: a drill-across child may target a group of linked facts.

    Sales (orders + returns, linked on the region key, two returns rows per
    order region) and Budget are separate groups aligned on the conformed
    period and region. Independently computed for 2024/101: orders 8 + 4 = 12
    (a flat join would count 24), returns 1.50 + 1.50 = 3.00, budget 3 + 2 = 5.
    """
    from shared.db.models import Join

    async with _isolated_catalog() as (factory, schema):
        ids = await _seed_same_model_sales_budget(factory, schema)
        returns_table, returns_key, returns_value = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        async with factory() as db:
            await db.execute(text(
                f'CREATE TABLE "{schema}".phase3_returns_fact (sales_region_key integer, value numeric)'
            ))
            await db.execute(
                text(f'INSERT INTO "{schema}".phase3_returns_fact VALUES (:r, :v)'),
                [{"r": 101, "v": Decimal("1.50")}, {"r": 101, "v": Decimal("1.50")}],
            )
            db.add(ModelTable(
                id=returns_table, model_id=ids.root_model, source_id=ids.root_source,
                table_type="fact", physical_name=f"{schema}.phase3_returns_fact",
                alias="returns", display_name="Returns",
            ))
            await db.flush()
            db.add_all([
                ModelColumn(id=returns_key, model_table_id=returns_table,
                            column_name="sales_region_key", data_type="integer", is_nullable=False),
                ModelColumn(id=returns_value, model_table_id=returns_table,
                            column_name="value", data_type="numeric", is_nullable=True),
            ])
            await db.flush()
            db.add_all([
                Measure(id=uuid.uuid4(), model_id=ids.root_model, name="returns",
                        source_column_id=returns_value, measure_type="standard",
                        data_type="numeric", default_agg="sum"),
                FactGroupTableBinding(id=uuid.uuid4(), fact_group_id=ids.root_group,
                                      model_table_id=returns_table),
                Join(id=uuid.uuid4(), model_id=ids.root_model,
                     left_table_id=ids.root_table, left_column_id=ids.root_region,
                     right_table_id=returns_table, right_column_id=returns_key,
                     join_type="left", cardinality="many_to_many",
                     population_participation="population_defining"),
            ])
            await db.flush()
            version = await db.get(ModelVersion, ids.root_version)
            version.snapshot_json = await snapshot_model(ids.root_model, db)
            model = await db.get(Model, ids.root_model)
            model.deploy_epoch += 1
            await db.commit()
        await _clear_published_semantic_programs(factory, ids)
        response = await _execute(
            factory, ids,
            principal=_ADMIN_PRINCIPAL,
            request=routes.ExecuteRequest(
                model_id=str(ids.root_model), protocol="jdbc", force_route="source",
                raw_query=(
                    'SELECT "shared_period", "shared_region", SUM("actual_sales") AS "actual_sales", '
                    'SUM("returns") AS "returns", SUM("budget") AS "budget" FROM "phase3orders" '
                    'WHERE "shared_region" = 101 GROUP BY "shared_period", "shared_region" '
                    'ORDER BY "shared_period", "shared_region"'
                ),
            ),
        )
        assert response.route_type == "composite"
        assert response.rows == [{
            "shared_period": 2024, "shared_region": 101,
            "actual_sales": Decimal("12.00"), "returns": Decimal("3.00"), "budget": Decimal("5.00"),
        }]
        # Three staged operands release every build slot they held (the
        # finished marker is row_count; reserved rows are recorded apart).
        runtime_engine = create_async_engine(_RUNTIME_URL, future=True)
        try:
            async with runtime_engine.connect() as conn:
                active_builds = (await conn.execute(
                    text("SELECT active_builds FROM workarea.capacity")
                )).scalar_one()
        finally:
            await runtime_engine.dispose()
        assert active_builds == 0


async def _add_variance_composite(factory, ids) -> None:
    """Lane 4: a composite measure `variance = actual_sales - budget` in the model."""
    sales_operand, budget_operand = str(uuid.uuid4()), str(uuid.uuid4())
    program = {
        "kind": "composite_measure",
        "operands": [
            {"id": sales_operand, "name": "operand_1", "model_id": str(ids.root_model),
             "fact_group_id": str(ids.root_group), "measure_ids": [str(ids.root_measure)],
             "dimension_bindings": []},
            {"id": budget_operand, "name": "operand_2", "model_id": str(ids.root_model),
             "fact_group_id": str(ids.other_group), "measure_ids": [str(ids.other_measure)],
             "dimension_bindings": []},
        ],
        "combine": {"op": "sub", "args": [
            {"ref": {"operand_id": sales_operand, "measure_id": str(ids.root_measure)}},
            {"ref": {"operand_id": budget_operand, "measure_id": str(ids.other_measure)}},
        ]},
        "output": {"shape": "measure", "alignment": [],
                   "columns": [{"name": "variance", "data_type": "numeric", "source": None}]},
    }
    recipe_id = uuid.uuid4()
    async with factory() as db:
        db.add(ProjectCrossModelRecipe(
            id=recipe_id, project_id=ids.project, name="composite:variance",
            parameters=[], steps=[], semantic_program=program,
        ))
        await db.flush()
        db.add(Measure(
            id=uuid.uuid4(), model_id=ids.root_model, name="variance",
            measure_type="composite", data_type="numeric", default_agg="sum",
            semantic_program_id=recipe_id,
        ))
        await db.flush()
        version = await db.get(ModelVersion, ids.root_version)
        version.snapshot_json = await snapshot_model(ids.root_model, db)
        model = await db.get(Model, ids.root_model)
        model.deploy_epoch += 1
        await db.commit()
    invalidate(ids.root_model)


@pytest.mark.parametrize("aggregation,operand_count", [("SUM", 2), ("AVG", 3), ("COUNT", 3)])
async def test_composite_and_native_aggregations_keep_independent_known_answers(aggregation, operand_count):
    """Bug-11229: SUM sharing cannot substitute for a requested AVG or COUNT.
    Bug-11275: added native operands retain exact-result reuse identity.
    """
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed_same_model_sales_budget(factory, schema)
        await _clear_published_semantic_programs(factory, ids)
        await _add_variance_composite(factory, ids)
        async with factory() as db:
            actual = (await db.execute(text(
                f'SELECT sales_region_key, SUM(value), {aggregation}(value) '
                f'FROM "{schema}".phase3_orders_fact GROUP BY sales_region_key ORDER BY sales_region_key'
            ))).all()
            budget = dict((await db.execute(text(
                f'SELECT budget_region_code, SUM(value) FROM "{schema}".phase3_payments_fact '
                'GROUP BY budget_region_code'
            ))).all())
        answer = await _execute(factory, ids, principal=None, request=routes.ExecuteRequest(
            model_id=str(ids.root_model), protocol="jdbc", force_route="source",
            raw_query=(f'SELECT shared_region, SUM(variance) AS variance, '
                       f'{aggregation}(actual_sales) AS actual FROM phase3orders '
                       'GROUP BY shared_region ORDER BY shared_region'),
        ))
        assert answer.rows == [
            {"shared_region": region, "variance": total - budget[region], "actual": value}
            for region, total, value in actual
        ]
        receipt = await _read_runtime_parent_receipt(answer, ids)
        assert len(receipt.payload["binding"]["operands"]) == operand_count
        await _assert_receipt_read_recent_compare(factory, ids, answer.receipt_id, exact_result=True)


@pytest.mark.parametrize("projection,grouping", [
    ("COUNT(variance) AS n", ""), ("AVG(variance) AS average", "GROUP BY shared_region"),
    ("COUNT(DISTINCT variance) AS n", "GROUP BY shared_region"),
])
async def test_computed_output_unsupported_aggregate_refuses_before_source(projection, grouping, monkeypatch):
    """Bug-11230: a calculated money value cannot be delivered as count/average."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed_same_model_sales_budget(factory, schema)
        await _clear_published_semantic_programs(factory, ids)
        await _add_variance_composite(factory, ids)
        execute = AsyncMock(wraps=routes.execute_routed_query)
        monkeypatch.setattr(qr_routed_execution, "execute_routed_query", execute)
        dimensions = "shared_region, " if grouping else ""
        with pytest.raises(HTTPException) as refused:
            await _execute(factory, ids, principal=None, request=routes.ExecuteRequest(
                model_id=str(ids.root_model), protocol="jdbc", force_route="source",
                raw_query=f'SELECT {dimensions}{projection} FROM phase3orders {grouping}',
            ))
        assert refused.value.status_code == 422
        assert refused.value.detail["error_type"] == "composed_query_unsupported"
        execute.assert_not_awaited()


@pytest.mark.parametrize("projection", [
    "shared_period + 1", "COALESCE(shared_period, 0)", "CAST(shared_period AS TEXT)",
])
async def test_composed_dimension_expression_refuses_before_source(projection, monkeypatch):
    """Bug-11231: no original year can be returned under a transformed-year label."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed_same_model_sales_budget(factory, schema)
        await _clear_published_semantic_programs(factory, ids)
        execute = AsyncMock(wraps=routes.execute_routed_query)
        monkeypatch.setattr(qr_routed_execution, "execute_routed_query", execute)
        with pytest.raises(HTTPException) as refused:
            await _execute(factory, ids, principal=None, request=routes.ExecuteRequest(
                model_id=str(ids.root_model), protocol="jdbc", force_route="source",
                raw_query=(f'SELECT {projection} AS report_year, SUM(actual_sales), SUM(budget) '
                           'FROM phase3orders GROUP BY shared_period'),
            ))
        assert refused.value.status_code == 422
        assert "parent dimensions must be plain columns" in str(refused.value.detail)
        execute.assert_not_awaited()


@pytest.mark.parametrize("window,visible", [
    ("LIMIT 101", True), ("LIMIT 1 OFFSET 0", True), ("LIMIT 0", False),
    ("LIMIT 1 OFFSET 1", False), ("OFFSET 1", False),
    ("FETCH FIRST 1 ROWS ONLY", True), ("LIMIT ALL", True), ("LIMIT NULL", True),
])
async def test_mixed_grand_total_window_applies_only_to_parent(window, visible):
    """Bug-11233: client caps never remove a required scalar child answer."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed_same_model_sales_budget(factory, schema)
        await _clear_published_semantic_programs(factory, ids)
        await _add_variance_composite(factory, ids)
        async with factory() as db:
            actual = await db.scalar(text(f'SELECT SUM(value) FROM "{schema}".phase3_orders_fact'))
            budget = await db.scalar(text(f'SELECT SUM(value) FROM "{schema}".phase3_payments_fact'))
        answer = await _execute(factory, ids, principal=None, request=routes.ExecuteRequest(
            model_id=str(ids.root_model), protocol="jdbc", force_route="source", client_kind="agent",
            raw_query=f'SELECT SUM(actual_sales) AS actual, SUM(variance) AS variance FROM phase3orders {window}',
        ))
        assert answer.columns == ["actual", "variance"]
        assert answer.rows == ([{"actual": actual, "variance": actual - budget}] if visible else [])
        # Bug-11771: an ordinary and a composite-measure part read one deployment.
        assert answer.executed_deployed_version_id is not None
        assert answer.rows_returned == int(visible)
        assert len(answer.part_receipt_ids) == 2
        async with factory() as db:
            parts = (await db.execute(select(ExecutionReceipt).where(
                ExecutionReceipt.receipt_id.in_([uuid.UUID(value) for value in answer.part_receipt_ids])
            ))).scalars().all()
        assert len(parts) == 2
        assert all(part.payload["request"]["limit"] is None and part.payload["request"]["offset"] is None
                   for part in parts)
        assert all(part.payload["observation"]["rows_returned"] == 1 for part in parts)


@pytest.mark.parametrize("direction,nulls,expected_regions", [
    ("DESC", "LAST", [202, 101, 303]), ("DESC", "FIRST", [303, 202, 101]),
    ("ASC", "FIRST", [303, 101, 202]), ("ASC", "LAST", [101, 202, 303]),
])
async def test_composed_null_ordering_matches_source_on_cold_and_reused_answers(direction, nulls, expected_regions):
    """Bug-11234: NULL placement survives both composition and retained answer reads."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed_same_model_sales_budget(factory, schema)
        await _clear_published_semantic_programs(factory, ids)
        async with factory() as db:
            await db.execute(text(
                f'INSERT INTO "{schema}".phase3_payments_fact (budget_region_code, value) VALUES (303, 9.00)'
            ))
            await db.commit()
            oracle = (await db.execute(text(
                f'SELECT COALESCE(a.k, b.k) AS shared_region, a.actual, b.budget FROM '
                f'(SELECT sales_region_key AS k, SUM(value) AS actual FROM "{schema}".phase3_orders_fact '
                'GROUP BY sales_region_key) a FULL OUTER JOIN '
                f'(SELECT budget_region_code AS k, SUM(value) AS budget FROM "{schema}".phase3_payments_fact '
                f'GROUP BY budget_region_code) b ON a.k=b.k ORDER BY actual {direction} NULLS {nulls}, shared_region'
            ))).mappings().all()
        request = routes.ExecuteRequest(
            model_id=str(ids.root_model), protocol="jdbc", client_kind="agent",
            raw_query=('SELECT shared_region, SUM(actual_sales) AS actual, SUM(budget) AS budget '
                       f'FROM phase3orders GROUP BY shared_region ORDER BY actual {direction} NULLS {nulls}, shared_region'),
        )
        first = await _execute(factory, ids, principal=None, request=request)
        second = await _execute(factory, ids, principal=None, request=request.model_copy())
        assert first.rows == second.rows == [dict(row) for row in oracle]
        assert [row["shared_region"] for row in first.rows] == expected_regions
        for answer in (first, second):
            receipt = await _read_runtime_parent_receipt(answer, ids)
            assert receipt.payload["request"]["order_by"] == [["actual_sales", direction.lower()], ["shared_region", "asc"]]
            assert receipt.payload["request"]["order_nulls_first"] == [nulls == "FIRST", False]
            await _assert_receipt_read_recent_compare(factory, ids, answer.receipt_id)


async def test_published_composition_accepts_reordered_keys_and_preserves_public_columns():
    """Bug-11235: declared alignment order is independent of SELECT/GROUP BY order."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed_same_model_sales_budget(factory, schema)
        answer = await _execute(factory, ids, principal=None, request=routes.ExecuteRequest(
            model_id=str(ids.root_model), protocol="jdbc", force_route="source",
            raw_query=('SELECT shared_region AS region, shared_period AS year, SUM(actual_sales) AS actual, '
                       'SUM(budget) AS budget, SUM(variance) AS variance FROM phase3orders '
                       'GROUP BY shared_region, shared_period ORDER BY region'),
        ))
        assert answer.columns == ["region", "year", "actual", "budget", "variance"]
        assert answer.rows == [
            {"region": 101, "year": 2024, "actual": Decimal("12.00"), "budget": Decimal("5.00"), "variance": Decimal("7.00")},
            {"region": 202, "year": 2025, "actual": Decimal("100.00"), "budget": Decimal("7.00"), "variance": Decimal("93.00")},
        ]
        receipt = await _read_runtime_parent_receipt(answer, ids)
        assert [key["semantic_key"] for key in receipt.payload["binding"]["output"]["alignment"]] == [
            "shared_period", "shared_region",
        ]
        await _assert_receipt_read_recent_compare(factory, ids, answer.receipt_id)


@pytest.mark.parametrize("folding", [True, False], ids=["source-collation", "database-default"])
async def test_combined_text_keys_follow_the_source_equality_and_order(monkeypatch, folding):
    from dataclasses import replace

    from shared.db.runtime_workarea_contracts import quoted_relation

    async with _isolated_catalog() as (factory, schema):
        ids = await _seed_same_model_sales_budget(factory, schema)
        definition = "(provider = icu, locale = 'und-u-ks-level2', deterministic = false)"
        name = f"combined_keys_{uuid.uuid4().hex}"
        source_collation = f'"{schema}"."{name}"'
        runtime_collation = f'workarea."{name}"'
        runtime = create_async_engine(_RUNTIME_URL, future=True)
        try:
            async with factory() as db:
                if folding:
                    await db.execute(text(f"CREATE COLLATION {source_collation} {definition}"))
                type_sql = f"text COLLATE {source_collation}" if folding else "text"
                for table, key, key_id, rows in (
                    ("phase3_orders_fact", "sales_region_key", ids.root_region,
                     [{"key": "North", "value": 100}, {"key": "Zulu", "value": 3}, {"key": None, "value": 6}]),
                    ("phase3_payments_fact", "budget_region_code", ids.other_region,
                     [{"key": "NORTH", "value": 40}, {"key": "apple", "value": 4}, {"key": None, "value": 1}]),
                ):
                    await db.execute(text(f'TRUNCATE TABLE "{schema}".{table}'))
                    await db.execute(text(f'ALTER TABLE "{schema}".{table} ALTER COLUMN {key} DROP NOT NULL, '
                                          f'ALTER COLUMN {key} TYPE {type_sql} USING {key}::text'))
                    await db.execute(text(f'INSERT INTO "{schema}".{table} ({key}, value) VALUES (:key, :value)'), rows)
                    column = await db.get(ModelColumn, key_id)
                    column.data_type = "text"
                    column.is_nullable = True
                await db.flush()
                version = await db.get(ModelVersion, ids.root_version)
                version.snapshot_json = await snapshot_model(ids.root_model, db)
                oracle = [dict(row) for row in (await db.execute(text(f"""
                    WITH a AS (SELECT sales_region_key AS k, SUM(value) AS actual_sales
                               FROM "{schema}".phase3_orders_fact GROUP BY 1),
                         b AS (SELECT budget_region_code AS k, SUM(value) AS budget
                               FROM "{schema}".phase3_payments_fact GROUP BY 1),
                         keys AS (SELECT k FROM a UNION SELECT k FROM b)
                    SELECT keys.k AS shared_region, a.actual_sales, b.budget, a.actual_sales - b.budget AS variance
                    FROM keys LEFT JOIN a ON keys.k IS NOT DISTINCT FROM a.k
                              LEFT JOIN b ON keys.k IS NOT DISTINCT FROM b.k
                    ORDER BY keys.k NULLS LAST
                """))).mappings()]
                await db.commit()
            invalidate(ids.root_model)
            request = routes.ExecuteRequest(
                model_id=str(ids.root_model), protocol="jdbc",
                raw_query=('SELECT shared_region, SUM(actual_sales) AS actual_sales, SUM(budget) AS budget, '
                           'SUM(variance) AS variance FROM phase3orders GROUP BY shared_region '
                           'ORDER BY shared_region NULLS LAST'),
            )

            async def assert_comparison_refusal():
                with pytest.raises(HTTPException) as refused:
                    await _execute(factory, ids, principal=_ADMIN_PRINCIPAL, request=request)
                assert refused.value.status_code == 422
                assert refused.value.detail["error_type"] == "composed_query_unsupported"
                message = refused.value.detail["message"]
                # The column and the two sources the key is read from, as the modeller named them.
                assert all(name in message for name in ('"shared_region"', '"orders source"', '"payments source"')), message
                assert "give the key one spelling" in message and "use one shared list" in message
                async with factory() as db:
                    reset_request_pins()
                    with pytest.raises(HTTPException) as explained:
                        await routes._handle_explain(
                            request, db, principal=_ADMIN_PRINCIPAL,
                            current_user=CurrentUser(_USER, _TENANT, _USER, role="tenant_admin"),
                        )
                    assert explained.value.detail["message"] == message
                verdict = await _validate(factory, ids, principal=_ADMIN_PRINCIPAL, request=request)
                assert not verdict.ok and verdict.errors == [message]

            if folding:
                await assert_comparison_refusal()
                assert not await _published_runtime_generations(ids)
                async with runtime.begin() as connection:
                    await connection.execute(text(f"CREATE COLLATION {runtime_collation} {definition}"))

            def compare_rows(actual, expected):
                # Either spelling is a valid representative of this one equivalence class.
                def representative(row):
                    if folding and row["shared_region"] in {"North", "NORTH"}:
                        return {**row, "shared_region": "North"}
                    return row

                assert [representative(row) for row in actual] == [representative(row) for row in expected]

            published = await _execute(factory, ids, principal=_ADMIN_PRINCIPAL, request=request)
            compare_rows(published.rows, oracle)
            assert published.rows[-1] == {"shared_region": None, "actual_sales": 6, "budget": 1, "variance": 5}
            assert [row["variance"] for row in published.rows if row["shared_region"] in {"North", "NORTH"}] == (
                [60] if folding else [None, None]
            )
            await _clear_published_semantic_programs(factory, ids)
            await _add_variance_composite(factory, ids)
            cold = await _execute(factory, ids, principal=_ADMIN_PRINCIPAL, request=request)
            compare_rows(cold.rows, oracle)
            generations = {item.generation_id for item in await _published_runtime_generations(ids)}
            first_two = await _execute(factory, ids, principal=_ADMIN_PRINCIPAL, request=request.model_copy(
                update={"raw_query": request.raw_query + " LIMIT 2"},
            ))
            compare_rows(first_two.rows, oracle[:2])
            assert not first_two.truncated
            limited = await _execute(factory, ids, principal=_ADMIN_PRINCIPAL, request=request.model_copy(
                update={"raw_query": request.raw_query + " LIMIT 3", "row_limit": 2},
            ))
            compare_rows(limited.rows, oracle[:2])
            assert limited.truncated and limited.row_limit == 2
            assert generations == {item.generation_id for item in await _published_runtime_generations(ids)}

            if folding:
                execute = qr_query_observation.execute_deferred_observation

                async def with_duplicate(**kwargs):
                    result = await execute(**kwargs)
                    key = result.columns[0]
                    north = next((row for row in result.rows if row[key] == "North"), None)
                    if north is None:
                        return result
                    return replace(result, rows=(*result.rows, {**north, key: "NORTH"}))

                with monkeypatch.context() as scoped:
                    scoped.setattr(qr_query_observation, "execute_deferred_observation", with_duplicate)
                    with pytest.raises(HTTPException) as denied:
                        await _execute(factory, ids, principal=_ADMIN_PRINCIPAL,
                                       request=request.model_copy(update={"force_route": "source"}))
                assert denied.value.status_code == 422
                assert "duplicate alignment key" in str(denied.value.detail)
                assert generations == {item.generation_id for item in await _published_runtime_generations(ids)}

                # A staged column whose comparison has drifted cannot serve a warm hit.
                staged = await _published_runtime_generations(ids)
                async with runtime.begin() as connection:
                    for previous in staged:
                        await connection.execute(text(
                            f'ALTER TABLE {quoted_relation(previous.relation_name)} '
                            'ALTER COLUMN "__tessallite_alignment_0" TYPE text COLLATE "C"'
                        ))
                restarted = await _execute(factory, ids, principal=_ADMIN_PRINCIPAL, request=request)
                compare_rows(restarted.rows, oracle)
                rebuilt = {item.generation_id for item in await _published_runtime_generations(ids)}
                assert len(rebuilt - generations) == 2

                async with factory() as db:
                    await db.execute(text(f'ALTER TABLE "{schema}".phase3_payments_fact '
                                          'ALTER COLUMN budget_region_code TYPE text COLLATE "C"'))
                    await db.commit()
                await assert_comparison_refusal()
                assert rebuilt == {item.generation_id for item in await _published_runtime_generations(ids)}
                async with factory() as db:
                    await db.execute(text(f'ALTER TABLE "{schema}".phase3_orders_fact '
                                          'ALTER COLUMN sales_region_key TYPE text COLLATE "C"'))
                    await db.commit()
                changed = await _execute(factory, ids, principal=_ADMIN_PRINCIPAL, request=request)
                assert [(row["shared_region"], row["variance"]) for row in changed.rows] == [
                    ("NORTH", None), ("North", None), ("Zulu", None), ("apple", None), (None, 5),
                ]
                assert len({item.generation_id for item in await _published_runtime_generations(ids)} - rebuilt) == 2
        finally:
            if folding:
                await _retire_generations()
                async with runtime.begin() as connection:
                    await connection.execute(text(f"DROP COLLATION IF EXISTS {runtime_collation}"))
            await runtime.dispose()


async def test_composed_request_logs_one_optimizer_miss_per_operand():
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed_same_model_sales_budget(factory, schema)
        await _clear_published_semantic_programs(factory, ids)
        await _add_variance_composite(factory, ids)
        principal = _ADMIN_PRINCIPAL
        response = await _execute(
            factory, ids, principal=principal,
            request=routes.ExecuteRequest(
                model_id=str(ids.root_model), protocol="jdbc", force_route="source",
                raw_query='SELECT SUM("variance") AS "variance" FROM "phase3orders"',
            ),
        )
        assert response.rows == [{"variance": Decimal("100.00")}]
        async with factory() as db:
            misses = (await db.execute(select(QueryMissLog).where(
                QueryMissLog.model_id == ids.root_model,
            ))).scalars().all()
            assert len(misses) == 2
            assert {tuple(miss.requested_measures) for miss in misses} == {
                ("actual_sales",), ("budget",),
            }


async def test_composite_measure_answers_grouped_and_total_like_a_measure():
    """Lane 4: a composite measure is requested by name like any measure.

    Independently computed from the fixture rows: 2024/101 actual 8 + 4 = 12,
    budget 3 + 2 = 5, variance 7; 2025/202 actual 100, budget 7, variance 93;
    total actual 112, budget 12, variance 100.

    Guards Bug-14002 and Bug-17787.
    """
    from src.semantic.ordinary_programs import _ordinary_measure_operand_id

    async with _isolated_catalog() as (factory, schema):
        ids = await _seed_same_model_sales_budget(factory, schema)
        await _clear_published_semantic_programs(factory, ids)
        await _add_variance_composite(factory, ids)
        principal = _ADMIN_PRINCIPAL
        grouped = await _execute(
            factory, ids, principal=principal,
            request=routes.ExecuteRequest(
                model_id=str(ids.root_model), protocol="jdbc", force_route="source",
                raw_query=(
                    'SELECT "shared_period", "shared_region", SUM("actual_sales") AS "actual_sales", '
                    'SUM("variance") AS "variance" FROM "phase3orders" '
                    'GROUP BY "shared_period", "shared_region" ORDER BY "shared_period", "shared_region"'
                ),
            ),
        )
        assert grouped.route_type == "composite"
        assert grouped.rows == [
            {"shared_period": 2024, "shared_region": 101,
             "actual_sales": Decimal("12.00"), "variance": Decimal("7.00")},
            {"shared_period": 2025, "shared_region": 202,
             "actual_sales": Decimal("100.00"), "variance": Decimal("93.00")},
        ]
        await _assert_receipt_read_recent_compare(factory, ids, grouped.receipt_id)
        total = await _execute(
            factory, ids, principal=principal,
            request=routes.ExecuteRequest(
                model_id=str(ids.root_model), protocol="jdbc", force_route="source",
                raw_query='SELECT SUM("variance") AS "variance" FROM "phase3orders"',
            ),
        )
        assert total.rows == [{"variance": Decimal("100.00")}]

        # Bug-11219 (GR2-05): the bare grouped form answers the same — the
        # composite named like a dimension is normalized to the plain
        # aggregate the composer accepts, and returns the same numbers.
        bare = await _execute(
            factory, ids, principal=principal,
            request=routes.ExecuteRequest(
                model_id=str(ids.root_model), protocol="jdbc", force_route="source",
                raw_query=(
                    'SELECT "shared_period", "shared_region", "variance" FROM "phase3orders" '
                    'GROUP BY "shared_period", "shared_region" ORDER BY "shared_period", "shared_region"'
                ),
            ),
        )
        assert bare.route_type == "composite"
        assert bare.rows == [
            {"shared_period": 2024, "shared_region": 101, "variance": Decimal("7.00")},
            {"shared_period": 2025, "shared_region": 202, "variance": Decimal("93.00")},
        ]
        bare_total = await _execute(
            factory, ids, principal=principal,
            request=routes.ExecuteRequest(
                model_id=str(ids.root_model), force_route="source",
                raw_query='SELECT "variance" AS "pivot_value" FROM "phase3orders" GROUP BY ()',
            ),
        )
        assert bare_total.rows == [{"pivot_value": Decimal("100.00")}]
        async with factory() as db:
            current_user = CurrentUser(
                user_id="phase3-user", tenant_id=_TENANT, email=_USER,
                role="tenant_admin", roles=["tenant_admin"], raw_token="phase3-token",
            )
            total_request = routes.ExecuteRequest(
                model_id=str(ids.root_model), protocol="jdbc", force_route="source",
                raw_query='SELECT SUM("variance") AS "variance" FROM "phase3orders"',
            )
            explained = await routes._handle_explain(
                total_request, db, principal=principal, current_user=current_user,
            )
            validated = await routes._handle_validate(
                total_request, db, principal=principal, current_user=current_user,
            )
            assert explained.route_type == "composite"
            assert explained.rewritten_query is None
            assert explained.requested_measures == ["variance"]
            assert len(explained.composition_steps) == 2
            assert all(step["rewritten_query"] for step in explained.composition_steps)
            assert validated.ok is True
            assert validated.requested_measures == ["variance"]
        mixed = await _execute(
                factory, ids, principal=principal,
                request=routes.ExecuteRequest(
                    model_id=str(ids.root_model), protocol="jdbc", force_route="source",
                    raw_query=(
                        'SELECT SUM("variance") AS "variance", '
                        'SUM("actual_sales") AS "actual_sales" FROM "phase3orders"'
                    ),
                ),
            )
        assert mixed.rows == [{"variance": Decimal("100.00"), "actual_sales": Decimal("112.00")}]
        assert len(mixed.part_receipt_ids or []) == 2
        for part_receipt_id in mixed.part_receipt_ids:
            await _assert_receipt_read_recent_compare(factory, ids, part_receipt_id)
        async with factory() as db:
            receipts = (await db.execute(select(ExecutionReceipt).where(
                ExecutionReceipt.receipt_id.in_([uuid.UUID(value) for value in mixed.part_receipt_ids])
            ))).scalars().all()
            assert len(receipts) == 2
            assert all(receipt.model_id == ids.root_model for receipt in receipts)
        async with factory() as db:
            variance = (await db.execute(
                select(Measure).where(Measure.model_id == ids.root_model, Measure.name == "variance")
            )).scalar_one()
            recipe = await db.get(ProjectCrossModelRecipe, variance.semantic_program_id)
            second_recipe_id = uuid.uuid4()
            second_measure_id = uuid.uuid4()
            second_program = dict(recipe.semantic_program)
            sales_operand, budget_operand = second_program["operands"]
            sales_operand = {
                **sales_operand, "id": sales_operand["id"].upper(), "name": " OPERAND_1 ",
            }
            budget_operand = {
                **budget_operand,
                "id": _ordinary_measure_operand_id(
                    str(ids.root_model), str(ids.other_group), str(ids.other_measure),
                ),
                "name": " measure_3 ",
            }
            second_program["operands"] = [sales_operand, budget_operand]
            second_program["combine"] = {"op": "add", "args": [
                {"ref": {"operand_id": operand["id"], "measure_id": operand["measure_ids"][0]}}
                for operand in second_program["operands"]
            ]}
            second_program["output"] = {
                **second_program["output"],
                "columns": [{"name": "sales_plus_budget", "data_type": "numeric", "source": None}],
            }
            db.add(ProjectCrossModelRecipe(
                id=second_recipe_id, project_id=ids.project,
                name="composite:sales_plus_budget", parameters=[], steps=[],
                semantic_program=second_program,
            ))
            db.add(Measure(
                id=second_measure_id, model_id=ids.root_model, name="sales_plus_budget",
                measure_type="composite", data_type="numeric", default_agg="sum",
                semantic_program_id=second_recipe_id,
            ))
            await db.flush()
            version = await db.get(ModelVersion, ids.root_version)
            version.snapshot_json = await snapshot_model(ids.root_model, db)
            await db.commit()
        invalidate(ids.root_model)
        two_composites = await _execute(
                factory, ids, principal=principal,
                request=routes.ExecuteRequest(
                    model_id=str(ids.root_model), protocol="jdbc", force_route="source",
                    raw_query=(
                        'SELECT SUM("variance") AS "variance", '
                        'SUM("sales_plus_budget") AS "sales_plus_budget" FROM "phase3orders"'
                    ),
                ),
            )
        assert two_composites.rows == [{"variance": Decimal("100.00"), "sales_plus_budget": Decimal("124.00")}]
        assert len(two_composites.part_receipt_ids or []) == 2
        # A filter on a shared dimension that is not shown is applied inside
        # each fact group before it is totalled: region 101 is 12 - 5.
        filtered = await _execute(
            factory, ids, principal=principal,
            request=routes.ExecuteRequest(
                model_id=str(ids.root_model), protocol="jdbc", force_route="source",
                raw_query='SELECT SUM("variance") AS "variance" FROM "phase3orders" WHERE "shared_region" = 101',
            ),
        )
        assert filtered.rows == [{"variance": Decimal("7.00")}]
        # The composite formulas still use summed Budget when the native column asks for an average.
        grouped_two = await _execute(
            factory, ids, principal=principal,
            request=routes.ExecuteRequest(
                model_id=str(ids.root_model), protocol="jdbc", force_route="source",
                raw_query=(
                    'SELECT "shared_region", SUM("variance") AS "variance", '
                    'SUM("sales_plus_budget") AS "sales_plus_budget", AVG("budget") AS "mean_budget" '
                    'FROM "phase3orders" GROUP BY "shared_region" ORDER BY "shared_region"'
                ),
            ),
        )
        assert grouped_two.route_type == "composite"
        assert grouped_two.columns == ["shared_region", "variance", "sales_plus_budget", "mean_budget"]
        assert grouped_two.rows == [
            {"shared_region": 101, "variance": Decimal("7.00"), "sales_plus_budget": Decimal("17.00"),
             "mean_budget": Decimal("2.50")},
            {"shared_region": 202, "variance": Decimal("93.00"), "sales_plus_budget": Decimal("107.00"),
             "mean_budget": Decimal("7.00")},
        ]
        await _assert_receipt_read_recent_compare(factory, ids, grouped_two.receipt_id)
        # A composite total beside another total keeps the filter on each: 12 - 5 and 12.
        filtered_request = routes.ExecuteRequest(
            model_id=str(ids.root_model), protocol="jdbc", force_route="source",
            raw_query=('SELECT SUM("variance") AS "variance", SUM("actual_sales") AS "actual_sales" '
                       'FROM "phase3orders" WHERE "shared_region" = 101'),
        )
        filtered_mixed = await _execute(
            factory, ids, principal=principal, request=filtered_request,
        )
        assert filtered_mixed.rows == [{"variance": Decimal("7.00"), "actual_sales": Decimal("12.00")}]
        async with factory() as db:
            reset_request_pins()
            explained = await routes._handle_explain(
                filtered_request, db, principal=principal, current_user=current_user,
            )
            validated = await routes._handle_validate(
                filtered_request, db, principal=principal, current_user=current_user,
            )
        assert explained.route_type == "composite"
        assert [(part["measure"], part["route_type"]) for part in explained.composition_steps] == [
            ("variance", "composite"), ("actual_sales", "source"),
        ]
        assert validated.ok and validated.requested_measures == ["variance", "actual_sales"]

        region_filter = 'FROM "phase3orders" WHERE "shared_region" = 101'
        repeated = 'SUM("variance") AS amount, SUM("actual_sales") AS amount'
        for projection, expected, measures in (
            (repeated, {"amount": Decimal("7.00"), "amount_1": Decimal("12.00")},
             ["variance", "actual_sales"]),
            (repeated + ', COUNT("budget") AS amount_1',
             {"amount": Decimal("7.00"), "amount_2": Decimal("12.00"), "amount_1": 2},
             ["variance", "actual_sales", "budget"]),
            ('SUM("variance") AS amount, SUM("variance") AS amount',
             {"amount": Decimal("7.00"), "amount_1": Decimal("7.00")},
             ["variance", "variance"]),
        ):
            request = filtered_request.model_copy(update={"raw_query": f"SELECT {projection} {region_filter}"})
            response = await _execute(factory, ids, principal=principal, request=request)
            assert response.columns == list(expected)
            assert response.rows == [expected]
            assert response.column_roles == dict.fromkeys(expected, "measure")
            assert response.column_types["amount"] == "numeric"
            assert [response.output_measures[name].measure_name for name in response.columns] == measures
            async with factory() as db:
                reset_request_pins()
                plan = await routes._handle_explain(request, db, principal=principal, current_user=current_user)
                verdict = await routes._handle_validate(request, db, principal=principal, current_user=current_user)
            assert [step["measure"] for step in plan.composition_steps] == measures
            assert verdict.ok and verdict.requested_measures == list(dict.fromkeys(measures))

        unbound_table, unbound_group, unbound_column, unbound_measure = (uuid.uuid4() for _ in range(4))
        async with factory() as db:
            await db.execute(text(f'CREATE TABLE "{schema}".phase3_unallocated_fact (amount numeric)'))
            await db.execute(text(f'INSERT INTO "{schema}".phase3_unallocated_fact VALUES (250)'))
            db.add(ModelTable(
                id=unbound_table, model_id=ids.root_model, source_id=ids.root_source, table_type="fact",
                alias="unallocated", display_name="Unallocated", physical_name=f"{schema}.phase3_unallocated_fact",
            ))
            await db.flush()
            db.add_all([
                ModelColumn(id=unbound_column, model_table_id=unbound_table, column_name="amount", data_type="numeric"),
                FactGroup(id=unbound_group, model_id=ids.root_model, name="Unallocated", slug="unallocated"),
            ])
            await db.flush()
            db.add_all([
                Measure(id=unbound_measure, model_id=ids.root_model, name="unallocated_budget",
                        source_column_id=unbound_column, measure_type="standard", default_agg="sum", data_type="numeric"),
                FactGroupTableBinding(fact_group_id=unbound_group, model_table_id=unbound_table),
            ])
            await db.flush()
            version = await db.get(ModelVersion, ids.root_version)
            version.snapshot_json = await snapshot_model(ids.root_model, db)
            await db.commit()
        invalidate(ids.root_model)

        total_columns = ('SUM("variance") AS margin', 'SUM("unallocated_budget") AS budget')
        for projections in (total_columns, tuple(reversed(total_columns))):
            request = filtered_request.model_copy(
                update={"raw_query": f"SELECT {', '.join(projections)} {region_filter}"},
            )
            answer = await _execute(factory, ids, principal=principal, request=request)
            assert answer.columns == [projection.rsplit(" ", 1)[1] for projection in projections]
            assert answer.rows == [{"margin": Decimal("7.00"), "budget": None}]
            assert answer.column_types == {"margin": "numeric", "budget": "numeric"}
            assert answer.output_measures["budget"].measure_id == str(unbound_measure)
            async with factory() as db:
                reset_request_pins()
                plan = await routes._handle_explain(request, db, principal=principal, current_user=current_user)
                verdict = await routes._handle_validate(request, db, principal=principal, current_user=current_user)
            assert verdict.ok and plan.route_type == "composite"
            assert {step["measure"] for step in plan.composition_steps} == {"actual_sales", "budget"}
            assert all("WHERE" in step["rewritten_query"] and "101" in step["rewritten_query"]
                       for step in plan.composition_steps)
            receipt = await _read_runtime_parent_receipt(answer, ids)
            assert len(receipt.payload["observation"]["non_conformed_operands"]) == 1
            assert len(receipt.payload["children"]) == 2

        counted = filtered_request.model_copy(update={
            "raw_query": (f'SELECT SUM("variance") AS amount, COUNT("unallocated_budget") AS amount {region_filter}'),
        })
        counted_answer = await _execute(factory, ids, principal=principal, request=counted)
        assert counted_answer.columns == ["amount", "amount_1"]
        assert counted_answer.rows == [{"amount": Decimal("7.00"), "amount_1": None}]
        assert counted_answer.column_types == {"amount": "numeric", "amount_1": "bigint"}
        assert counted_answer.output_measures["amount_1"].measure_id == str(unbound_measure)

        standalone = filtered_request.model_copy(update={"raw_query": f"SELECT {total_columns[1]} {region_filter}"})
        with pytest.raises(HTTPException) as denied:
            await _execute(factory, ids, principal=principal, request=standalone)
        assert denied.value.status_code == 422
        assert not (await _validate(factory, ids, principal=principal, request=standalone)).ok

        persona_id = await _allow_list_persona(
            factory, ids,
            measure_ids=[ids.root_measure, ids.other_measure, variance.id],
            dimension_ids=[ids.root_dimension, ids.other_dimension],
        )
        with pytest.raises(HTTPException) as denied:
            await _execute_as_persona(factory, ids, persona_id, request.raw_query)
        assert denied.value.status_code in (403, 422)

        async with factory() as db:
            recipe = await db.get(ProjectCrossModelRecipe, variance.semantic_program_id)
            first, second = recipe.semantic_program["operands"]
            recipe.semantic_program = {
                **recipe.semantic_program,
                "operands": [first, {**second, "fact_group_id": str(unbound_group),
                                     "measure_ids": [str(unbound_measure)]}],
                "combine": {"op": "sub", "args": [
                    {"ref": {"operand_id": first["id"], "measure_id": str(ids.root_measure)}},
                    {"ref": {"operand_id": second["id"], "measure_id": str(unbound_measure)}},
                ]},
            }
            await db.flush()
            version = await db.get(ModelVersion, ids.root_version)
            version.snapshot_json = await snapshot_model(ids.root_model, db)
            await db.commit()
        invalidate(ids.root_model)
        with pytest.raises(HTTPException) as denied:
            await _execute(factory, ids, principal=principal, request=request)
        assert denied.value.status_code == 422
        assert not (await _validate(factory, ids, principal=principal, request=request)).ok


def _structured_user() -> CurrentUser:
    return CurrentUser(
        user_id="phase3-user", tenant_id=_TENANT, email=_USER,
        role="tenant_admin", roles=["tenant_admin"], raw_token="phase3-token",
    )


async def _plugin_composed(factory, ids, *, measures, dimensions=()):
    """The Excel add-in's composed path exactly as /plugin/execute calls it."""
    from src.api import plugin
    from src.ir.logical_query import LogicalQuery

    body = plugin.PluginExecuteRequest(
        project_id=str(ids.project), model_id=str(ids.root_model),
        measures=list(measures), dimensions=list(dimensions),
    )
    logical = LogicalQuery(
        model_id=str(ids.root_model), protocol="plugin", raw_query="",
        requested_measures=list(measures), requested_dimensions=list(dimensions),
        filters=[], grain=list(dimensions), order_by=[], limit=None, offset=None,
        query_fingerprint="structured-parity",
    )
    async with factory() as db:
        reset_request_pins()
        model = await db.get(Model, ids.root_model)
        response = await plugin._composed_response(
            db, body, logical, model, _structured_user(),
            filters=[], order_by=[(d, "asc") for d in dimensions], effective_limit=100,
        )
        await db.commit()
        return response


async def test_structured_client_mixed_totals_equal_direct_execute():
    """Bug-10450 (T20-A6-02): the add-in's composed path answers the mixed total
    and the two-composite total that /execute answers, with every part receipt."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed_same_model_sales_budget(factory, schema)
        await _clear_published_semantic_programs(factory, ids)
        await _add_variance_composite(factory, ids)
        direct = await _execute(
            factory, ids, principal=None,
            request=routes.ExecuteRequest(
                model_id=str(ids.root_model), protocol="jdbc",
                raw_query=(
                    'SELECT SUM("variance") AS "variance", '
                    'SUM("actual_sales") AS "actual_sales" FROM "phase3orders"'
                ),
            ),
        )
        structured = await _plugin_composed(factory, ids, measures=["variance", "actual_sales"])

        assert direct.rows == [{"variance": Decimal("100.00"), "actual_sales": Decimal("112.00")}]
        assert structured is not None
        assert structured.data == [{"variance": 100.0, "actual_sales": 112.0}] or \
            structured.data == direct.rows
        assert structured.route.reason == direct.reason
        assert len(structured.part_receipt_ids or []) == 2
        for part_receipt_id in structured.part_receipt_ids:
            await _assert_receipt_read_recent_compare(factory, ids, part_receipt_id)


@pytest.mark.parametrize("measures", [("actual_sales", "budget"), ("variance",)])
async def test_structured_grouped_answers_keep_denial_and_column_metadata(monkeypatch, measures):
    from src.api import headless, plugin
    from src.api.filter_contract import SemanticFilter

    async with _isolated_catalog() as (factory, schema):
        ids = await _seed_same_model_sales_budget(factory, schema, enable_rls=True)
        await _clear_published_semantic_programs(factory, ids)
        persona_id = uuid.uuid4()
        user = CurrentUser("metadata-reader", _TENANT, "metadata-reader@example.test",
                           role="member", roles=["member"])
        async with factory() as db:
            root_rule = await db.get(RowSecurityRule, ids.root_rule)
            root_rule.applies_to_roles = ["regional_reader"]
            db.add_all([
                RowSecurityRule(
                    model_id=ids.root_model, name="Budget readers", rule_type="role_predicate",
                    dimension_path="budget_region_code",
                    predicate_expression="in('budget_region_code', '101')",
                    applies_to_roles=["regional_reader"], is_enabled=True,
                ),
                UserAccessBinding(user_identity=user.user_id, role="viewer", project_id=ids.project),
                Persona(id=persona_id, model_id=ids.root_model, name="Reader", slug="reader",
                        audience_roles=["member"]),
            ])
            for dimension_id in (ids.root_period_dimension, ids.other_period_dimension):
                (await db.get(Dimension, dimension_id)).is_time_dim = True
            await db.flush()
            (await db.get(ModelVersion, ids.root_version)).snapshot_json = await snapshot_model(ids.root_model, db)
            (await db.get(Model, ids.root_model)).deploy_epoch += 1
            await db.commit()
        invalidate(ids.root_model)
        if measures == ("variance",):
            await _add_variance_composite(factory, ids)

        async def tenant_db(_tenant_id):
            async with factory() as db:
                reset_request_pins()
                yield db

        monkeypatch.setattr(headless, "get_tenant_db", tenant_db)
        monkeypatch.setattr(plugin, "get_tenant_db", tenant_db)
        request = dict(
            project_id=str(ids.project), model_id=str(ids.root_model),
            measures=list(measures), dimensions=["shared_period"], limit=2,
            order_by=[{"field": "shared_period", "direction": "desc"}],
        )
        excel = await plugin.plugin_execute(plugin.PluginExecuteRequest(**request), Response(), user)
        rest_request = headless.HeadlessQueryRequest(**request)
        rest = await headless.headless_query(rest_request, Response(), user)

        assert excel.data == rest.rows == []
        assert excel.security_rules_applied == rest.security_rules_applied == ["__deny_all__"]
        assert excel.complete and rest.complete
        assert excel.route.route_type == rest.route.route_type == "composite"
        assert excel.route.reason == rest.route.reason
        assert "Row security applied." in rest.route.reason
        assert excel.query["limit"] == 2
        assert excel.query["order_by"] == request["order_by"]
        assert excel.query["persona_id"] == str(persona_id)
        period = {
            "title": "Shared period", "type": "integer",
            "identity": {"id": str(ids.conformed_period), "grain_rank": 0},
        }
        assert excel.annotation["dimensions"] == excel.annotation["timeDimensions"] == {"shared_period": period}
        assert list(excel.annotation["measures"]) == list(measures)
        if measures == ("actual_sales", "budget"):
            assert [excel.annotation["measures"][name]["id"] for name in measures] == [
                str(ids.root_measure), str(ids.other_measure),
            ]
        assert rest.columns == ["shared_period", *measures]
        assert [(d.name, d.kind, d.aggregation) for d in rest.column_descriptors] == [
            ("shared_period", "dimension", None), *((measure, "measure", "sum") for measure in measures),
        ]
        assert rest.column_descriptors[0].is_time_dim
        assert rest.column_descriptors[0].display_name == "Shared period"
        assert rest.column_descriptors[0].data_type == period["type"]
        async with factory() as db:
            origins = await db.scalars(select(QueryLog.client_kind).where(
                QueryLog.model_id == ids.root_model, QueryLog.route_type == "composite",
            ))
            assert set(origins) == {"plugin", "headless"}
        repeat = await headless.headless_query(rest_request, Response(), user)
        next_page = await headless.headless_query(rest_request.model_copy(update={"offset": 2}), Response(), user)
        assert rest.query_id == repeat.query_id != next_page.query_id

        reader = CurrentUser(user.user_id, _TENANT, user.email,
                             role="member", roles=["member", "regional_reader"])
        allowed = await headless.headless_query(rest_request, Response(), reader)
        assert [row["shared_period"] for row in allowed.rows] == [2024]
        assert allowed.query_id != rest.query_id
        if measures == ("actual_sales", "budget"):
            filtered = [
                await headless.headless_query(rest_request.model_copy(update={
                    "filters": [SemanticFilter(dimension="shared_region", operator="in", values=[value])],
                }), Response(), reader)
                for value in (101, "101")
            ]
            assert filtered[0].rows == filtered[1].rows == allowed.rows
            assert filtered[0].query_id != filtered[1].query_id

        async with factory() as db:
            rules = (await db.scalars(select(RowSecurityRule).where(
                RowSecurityRule.model_id == ids.root_model,
                RowSecurityRule.is_enabled.is_(True),
            ))).all()
            for rule in rules:
                rule.predicate_expression = f"in('{rule.dimension_path}', '202')"
            await db.commit()
        changed_policy = await headless.headless_query(rest_request, Response(), reader)
        assert [row["shared_period"] for row in changed_policy.rows] == [2025]
        assert changed_policy.security_rules_applied == allowed.security_rules_applied
        assert changed_policy.query_id != allowed.query_id

        other_reader = CurrentUser("other-reader", _TENANT, "other-reader@example.test",
                                   role="member", roles=reader.roles)
        async with factory() as db:
            db.add(UserAccessBinding(user_identity=other_reader.user_id, role="viewer", project_id=ids.project))
            await db.commit()
        other_principal = await headless.headless_query(rest_request, Response(), other_reader)
        assert other_principal.rows == changed_policy.rows
        assert other_principal.query_id != changed_policy.query_id

        if measures == ("actual_sales", "budget"):
            async with factory() as db:
                (await db.get(Measure, ids.other_measure)).default_agg = "p50"
                await db.flush()
                (await db.get(ModelVersion, ids.root_version)).snapshot_json = await snapshot_model(ids.root_model, db)
                (await db.get(Model, ids.root_model)).deploy_epoch += 1
                await db.commit()
            invalidate(ids.root_model)
            adapters = (
                (plugin.plugin_execute, plugin.PluginExecuteRequest(**request)),
                (headless.headless_query, rest_request),
            )
            for handler, body in adapters:
                with pytest.raises(HTTPException) as unsupported:
                    await handler(body, Response(), reader)
                assert unsupported.value.status_code == 422
                assert unsupported.value.detail["error_type"] == "composed_query_unsupported"

            async with factory() as db:
                persona = await db.get(Persona, persona_id)
                persona.included_measure_ids = [str(ids.root_measure)]
                await db.commit()
            for handler, body in adapters:
                with pytest.raises(HTTPException) as withheld:
                    await handler(body, Response(), reader)
                assert withheld.value.detail["error_code"] == "OBJECT_NOT_AVAILABLE"
                assert "p50" not in str(withheld.value.detail)


@pytest.mark.parametrize("composed", [False, True])
async def test_headless_literal_and_pattern_filters_return_distinct_pages(monkeypatch, composed):
    from src.api import headless

    async with _isolated_catalog() as (factory, schema):
        ids = await _seed_same_model_sales_budget(factory, schema)
        async with factory() as db:
            for table, column, column_id in (
                ("phase3_orders_fact", "sales_region_key", ids.root_region),
                ("phase3_payments_fact", "budget_region_code", ids.other_region),
            ):
                await db.execute(text(
                    f'ALTER TABLE "{schema}"."{table}" ALTER COLUMN "{column}" TYPE text '
                    f"USING CASE WHEN {column} = 101 THEN 'West' ELSE 'Northwest West_' END"
                ))
                (await db.get(ModelColumn, column_id)).data_type = "text"
            await db.flush()
            (await db.get(ModelVersion, ids.root_version)).snapshot_json = await snapshot_model(ids.root_model, db)
            await db.commit()
        await _clear_published_semantic_programs(factory, ids)

        async def tenant_db(_tenant_id):
            async with factory() as db:
                reset_request_pins()
                yield db

        monkeypatch.setattr(headless, "get_tenant_db", tenant_db)
        dimension = "shared_region" if composed else "sales_region_key"
        user = CurrentUser(_USER, _TENANT, _USER, role="tenant_admin")

        async def query(operator, value):
            request = headless.HeadlessQueryRequest(
                project_id=str(ids.project), model_id=str(ids.root_model),
                measures=["actual_sales", "budget"] if composed else ["actual_sales"],
                dimensions=[dimension], order_by=[{"field": dimension}],
                filters=[{"dimension": dimension, "operator": operator, "value": value}],
            )
            return await headless.headless_query(request, Response(), user)

        literal = await query("contains", "West")
        pattern = await query("like", "West")
        same_pattern = await query("like", "%West%")
        wildcard = await query("contains", "_")
        complement = await query("notContains", "_")
        repeat = await query("contains", "West")

        expected = [
            {dimension: "Northwest West_", "actual_sales": 100},
            {dimension: "West", "actual_sales": 12},
        ]
        if composed:
            expected[0]["budget"], expected[1]["budget"] = 7, 5
        assert literal.rows == same_pattern.rows == repeat.rows == expected
        assert pattern.rows == complement.rows == expected[1:]
        assert wildcard.rows == expected[:1]
        assert repeat.query_id == literal.query_id
        assert len({literal.query_id, pattern.query_id, same_pattern.query_id}) == 3
        assert (literal.route.route_type == "composite") is composed

        if not composed:
            async with factory() as db:
                validation = await routes._handle_validate(
                    routes.ExecuteRequest(
                        model_id=str(ids.root_model), protocol="jdbc",
                        raw_query=(
                            "SELECT sales_region_key, SUM(actual_sales) FROM phase3orders "
                            "WHERE sales_region_key LIKE '%West!_%' ESCAPE '!' "
                            "GROUP BY sales_region_key"
                        ),
                    ),
                    db, principal=_ADMIN_PRINCIPAL,
                )
            assert validation.ok
            assert validation.filters == [{
                "dimension_name": "sales_region_key", "operator": "like",
                "pattern": "%West!_%", "like_escape": "!",
            }]


async def test_headless_mixed_totals_keep_persona_defaults_in_result_identity(monkeypatch):
    from src.api import headless

    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", output_shape="measure")
        emea_id, apac_id = uuid.uuid4(), uuid.uuid4()
        async with factory() as db:
            await acquire_model_definition_lock(db, ids.root_model)
            (await db.get(RowSecurityRule, ids.root_rule)).is_enabled = False
            for persona_id, region in ((emea_id, "EMEA"), (apac_id, "APAC")):
                db.add(Persona(id=persona_id, model_id=ids.root_model, name=region,
                               slug=region.lower(), audience_roles=["tenant_admin"],
                               default_filters={str(ids.root_dimension): region}))
            await db.commit()

        async def tenant_db(_tenant_id):
            async with factory() as db:
                reset_request_pins()
                yield db

        monkeypatch.setattr(headless, "get_tenant_db", tenant_db)
        user = _structured_user()
        request = headless.HeadlessQueryRequest(
            project_id=str(ids.project), model_id=str(ids.root_model),
            measures=["combined_value", "value"], persona_id=str(emea_id),
        )
        emea = await headless.headless_query(request, Response(), user)
        apac = await headless.headless_query(
            request.model_copy(update={"persona_id": str(apac_id)}), Response(), user,
        )
        assert emea.rows == [{"combined_value": 22, "value": 12}]
        assert apac.rows == [{"combined_value": 110, "value": 100}]
        assert emea.query_id != apac.query_id

        async with factory() as db:
            await acquire_model_definition_lock(db, ids.root_model)
            (await db.get(Persona, emea_id)).default_filters = {str(ids.root_dimension): "APAC"}
            await db.commit()
        changed = await headless.headless_query(request, Response(), user)
        repeat = await headless.headless_query(request, Response(), user)
        assert changed.rows == apac.rows
        assert changed.query_id == repeat.query_id
        assert changed.query_id not in {emea.query_id, apac.query_id}


async def test_structured_client_composes_a_count_distinct_measure():
    """Bug-10451 (T20-A6-03): a native COUNT DISTINCT measure beside a measure of
    another fact group is composed with COUNT(DISTINCT ...), never COUNT.
    The answer's internal log record is written.
    """
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed_same_model_sales_budget(factory, schema)
        await _clear_published_semantic_programs(factory, ids)
        async with factory() as db:
            root = await db.get(Measure, ids.root_measure)
            db.add(Measure(
                id=uuid.uuid4(), model_id=ids.root_model, name="distinct_sales_values",
                measure_type=root.measure_type, data_type="integer",
                default_agg="count_distinct", source_column_id=root.source_column_id,
            ))
            await db.flush()
            version = await db.get(ModelVersion, ids.root_version)
            version.snapshot_json = await snapshot_model(ids.root_model, db)
            model = await db.get(Model, ids.root_model)
            model.deploy_epoch += 1
            await db.commit()
        invalidate(ids.root_model)

        structured = await _plugin_composed(
            factory, ids, measures=["distinct_sales_values", "budget"],
            dimensions=["shared_region"],
        )
        direct = await _execute(
            factory, ids, principal=None,
            request=routes.ExecuteRequest(
                model_id=str(ids.root_model), protocol="jdbc",
                raw_query=(
                    'SELECT "shared_region", COUNT(DISTINCT "distinct_sales_values") '
                    'AS "distinct_sales_values", SUM("budget") AS "budget" '
                    'FROM "phase3orders" GROUP BY "shared_region" ORDER BY "shared_region"'
                ),
            ),
        )

        # Region 101 has sales 8 and 4 (two distinct), 202 has 100 (one).
        assert [(int(r["shared_region"]), int(r["distinct_sales_values"])) for r in direct.rows] == [
            (101, 2), (202, 1),
        ]
        assert structured is not None
        assert structured.annotation["dimensions"]["shared_region"]["type"] == direct.column_types["shared_region"]
        assert [
            (int(r["shared_region"]), int(r["distinct_sales_values"]), Decimal(str(r["budget"])))
            for r in structured.data
        ] == [
            (int(r["shared_region"]), int(r["distinct_sales_values"]), Decimal(str(r["budget"])))
            for r in direct.rows
        ]
        await _assert_receipt_read_recent_compare(factory, ids, direct.receipt_id)
        await _assert_receipt_read_recent_compare(
            factory, ids, direct.receipt_id, exact_result=True,
        )


async def test_bug10445_drill_across_count_returns_integers():
    """Bug-10445: COUNT across separate fact groups returns integers, as the
    same count on one fact group does, not NUMERIC values clients read as text."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed_same_model_sales_budget(factory, schema)
        await _clear_published_semantic_programs(factory, ids)
        response = await _execute(
            factory, ids,
            principal=_ADMIN_PRINCIPAL,
            request=routes.ExecuteRequest(
                model_id=str(ids.root_model), protocol="jdbc", force_route="source",
                raw_query=(
                    'SELECT "shared_region", COUNT("actual_sales") AS "actual_sales", '
                    'SUM("budget") AS "budget" FROM "phase3orders" '
                    'GROUP BY "shared_region" ORDER BY "shared_region"'
                ),
            ),
        )

        assert response.route_type == "composite"
        # Region 101 has two sales rows (8 and 4), region 202 one (100).
        assert [(int(r["shared_region"]), r["actual_sales"]) for r in response.rows] == [
            (101, 2), (202, 1),
        ]
        assert all(type(r["actual_sales"]) is int for r in response.rows)
        assert all(isinstance(r["budget"], Decimal) for r in response.rows)
        await _assert_receipt_read_recent_compare(factory, ids, response.receipt_id)


async def test_foreign_operand_runs_under_the_persona_chosen_for_its_model():
    """Bug-10452 (T20-A6-04): a member assigned two Personas on the foreign
    model must pick one; the pick is honoured for that operand (North narrows
    the foreign total), no pick is refused as before, and a Persona of another
    model is refused by the ordinary resolver."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add")
        north, everything = uuid.uuid4(), uuid.uuid4()
        async with factory() as db:
            for persona_id, name, filters in (
                (north, "North", {str(ids.other_dimension): {"eq": "EMEA"}}),
                (everything, "Everything", {}),
            ):
                db.add(Persona(
                    id=persona_id, model_id=ids.other_model, name=f"Phase 3 {name}",
                    slug=f"phase3-{name.lower()}-{persona_id.hex[:8]}",
                    audience_roles=["member"], default_filters=filters,
                    bypass_row_security=False,
                ))
            db.add(UserAccessBinding(
                id=uuid.uuid4(), user_identity="phase3-user", role="viewer",
                project_id=ids.project, model_id=None,
            ))
            await db.commit()

        def request(choices):
            return routes.ExecuteRequest(**{
                **_request(ids).model_dump(), "model_personas": choices,
            })

        # Root 8 + 4 + 100 = 112; foreign EMEA 3, APAC 7.
        chosen_north = await _execute(factory, ids, principal=None, role="member",
                                      request=request({str(ids.other_model): str(north)}))
        chosen_all = await _execute(factory, ids, principal=None, role="member",
                                    request=request({str(ids.other_model): str(everything)}))
        assert chosen_north.rows == [{"combined_value": Decimal("115.00")}]
        assert chosen_all.rows == [{"combined_value": Decimal("122.00")}]
        # The receipt records the Persona each operand actually ran under.
        receipt = await _read_runtime_parent_receipt(chosen_north, ids)
        assert str(north) in json.dumps(receipt.payload.get("children"), default=str)

        with pytest.raises(HTTPException) as no_choice:
            await _execute(factory, ids, principal=None, role="member", request=request(None))
        assert "multiple personas" in str(no_choice.value.detail).lower()

        with pytest.raises(HTTPException) as wrong_model:
            await _execute(factory, ids, principal=None, role="member",
                           request=request({str(ids.other_model): str(uuid.uuid4())}))
        assert wrong_model.value.status_code in (403, 404, 422)


async def test_shared_item_bind_requires_each_operand_population(monkeypatch):
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add")
        north, broad = uuid.uuid4(), uuid.uuid4()
        async with factory.begin() as db:
            (await db.get(RowSecurityRule, ids.root_rule)).is_enabled = False
            db.add_all([
                Persona(model_id=ids.other_model, id=north, name="North", slug="north",
                        audience_roles=["tenant_admin"], default_filters={str(ids.other_dimension): {"eq": "EMEA"}}),
                Persona(model_id=ids.other_model, id=broad, name="Broad", slug="broad",
                        audience_roles=["tenant_admin"]),
            ])

        async def tenant_db(_tenant_id):
            reset_request_pins()
            async with factory() as db:
                yield db

        monkeypatch.setattr(routes._owner_db_session, "get_tenant_db", tenant_db)
        caller = CurrentUser("phase3-user", _TENANT, _USER, role="tenant_admin")

        async def shared_verdict(persona_id, *, saved_item=True):
            result = await routes.explain_batch(routes.BatchExplainRequest(
                model_id=str(ids.root_model), statements=[_request(ids).raw_query],
                model_personas={str(ids.other_model): str(persona_id)},
                saved_item=saved_item,
            ), current_user=caller)
            return result.verdicts

        assert await shared_verdict(broad) == [True]
        assert await shared_verdict(north, saved_item=False) == [True]
        assert await shared_verdict(north) == [False]
        async with factory.begin() as db:
            db.add(RowSecurityRule(
                model_id=ids.other_model, name="Payments region",
                dimension_path="region", rule_type="role_predicate",
                predicate_expression="in('region', 'EMEA')", applies_to_roles=["tenant_admin"],
            ))
        assert await shared_verdict(broad, saved_item=False) == [True]
        assert await shared_verdict(broad) == [False]


async def test_window_share_query_keeps_value_lineage_for_ai_disclosure():
    """Bug-10457: a per-group share written with a window expression runs as
    complex SQL and still reports the physical columns it read, so the agent's
    disclosure check can admit (or withhold) it like an ordinary query."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add")
        response = await _execute(
            factory, ids, principal=None,
            request=routes.ExecuteRequest(
                model_id=str(ids.root_model), protocol="jdbc", force_route="source",
                raw_query=(
                    'SELECT "region", SUM("value") / NULLIF(SUM(SUM("value")) OVER (), 0) AS "share" '
                    'FROM "phase3orders" GROUP BY "region" ORDER BY "region"'
                ),
            ),
        )
        shares = {row["region"]: Decimal(str(row["share"])).quantize(Decimal("0.0001"))
                  for row in response.rows}
        # Root rows: EMEA 8 + 4 = 12, APAC 100; total 112.
        assert shares == {"APAC": Decimal("0.8929"), "EMEA": Decimal("0.1071")}
        lineage = {(item["model_id"], item["column_id"]) for item in response.bound_source_columns or []}
        assert (str(ids.root_model), str(ids.root_value)) in lineage
        assert (str(ids.root_model), str(ids.root_region)) in lineage


# QT-B: the agent planner's analytic expressions, in the exact SQL shape the
# agent renders (tools/expressions.py + exec/query.py), run on the governed
# path with values and physical lineage. Root rows: EMEA 8 and 4, APAC 100.
_QT_B_CASES = {
    "stddev": (
        'SELECT STDDEV("value") AS "sd" FROM "phase3orders"',
        [{"sd": Decimal("54.3078")}],
    ),
    "median": (
        'SELECT PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY "value") AS "p50" FROM "phase3orders"',
        [{"p50": Decimal("8.0000")}],
    ),
    "ntile": (
        'SELECT "region", SUM("value") AS "value", NTILE(2) OVER (ORDER BY SUM("value") DESC) AS "tile" '
        'FROM "phase3orders" GROUP BY "region" ORDER BY "region" ASC',
        [{"region": "APAC", "value": Decimal("100.0000"), "tile": Decimal("1.0000")},
         {"region": "EMEA", "value": Decimal("12.0000"), "tile": Decimal("2.0000")}],
    ),
    "running_sum": (
        'SELECT "region", SUM(SUM("value")) OVER (ORDER BY "region" ASC ROWS BETWEEN UNBOUNDED '
        'PRECEDING AND CURRENT ROW) AS "running" FROM "phase3orders" GROUP BY "region" ORDER BY "region" ASC',
        [{"region": "APAC", "running": Decimal("100.0000")},
         {"region": "EMEA", "running": Decimal("112.0000")}],
    ),
    "top_n_per_group": (
        'SELECT "region", "value", "rank_in_region", "overall_rank" FROM (SELECT "region", SUM("value") AS "value", '
        'ROW_NUMBER() OVER (PARTITION BY "region" ORDER BY SUM("value") DESC) AS "rank_in_region", '
        'ROW_NUMBER() OVER (ORDER BY SUM("value") DESC) AS "overall_rank" '
        'FROM "phase3orders" GROUP BY "region") AS "ranked" WHERE "overall_rank" <= 1 '
        'ORDER BY "overall_rank" ASC LIMIT 101',
        [{"region": "APAC", "value": Decimal("100.0000"),
          "rank_in_region": Decimal("1.0000"), "overall_rank": Decimal("1.0000")}],
    ),
    "two_level_average": (
        'SELECT AVG("value") AS "avg_region_total" FROM (SELECT "region", SUM("value") AS "value" '
        'FROM "phase3orders" GROUP BY "region") AS "base" LIMIT 101',
        [{"avg_region_total": Decimal("56.0000")}],
    ),
}


# The two services both own a package named ``src``. Keep the Agent's real
# execute_query and deployed metadata reads in its own process, forwarding only
# the HTTP seam to this fixture's real governed router/executor.
_AGENT_QUANTILE_QUERY_PROCESS = r'''
import asyncio, json as jsonlib, os, sys, uuid
from unittest.mock import patch
import httpx
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from src.exec.query import execute_query
from src.tools.spec import QueryToolCall

class RouterBridge:
    def __init__(self, **kwargs):
        pass
    async def __aenter__(self):
        return self
    async def __aexit__(self, *exc):
        return False
    async def post(self, url, *, json, headers):
        print(jsonlib.dumps({'request': json}), flush=True)
        payload = jsonlib.loads(await asyncio.to_thread(sys.stdin.readline))
        return httpx.Response(200, json=payload)

async def main():
    config = jsonlib.loads(sys.argv[1])
    engine = create_async_engine(os.environ['TESSALLITE_PHASE3_COMPOSITE_DB_URL'],
        connect_args={'server_settings': {'search_path': config['schema']}})
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory() as db:
            with patch('src.exec.query.httpx.AsyncClient', RouterBridge):
                result = await execute_query(db, QueryToolCall(**config['call']), 'phase3-token',
                    allowed_model_ids={uuid.UUID(config['call']['model_id'])})
            print(jsonlib.dumps({'result': {'sql': result.sql, 'rows': result.rows,
                'route_type': result.route_type, 'receipt_id': result.receipt_id}},
                default=str), flush=True)
    finally:
        await engine.dispose()

asyncio.run(main())
'''


@pytest.mark.parametrize("aggregation,fraction,expected", [("p50", 0.5, 10), ("p90", 0.9, 26)])
@pytest.mark.parametrize("having_operator", [None, "gt", "lt"])
async def test_agent_deployed_quantile_defaults_execute_governed_with_flat_having(
    aggregation, fraction, expected, having_operator,
):
    """Bug-11241: actual deployed-default execute_query returns source quantiles."""
    import sqlglot
    from sqlglot import exp

    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", root_rows=[
            {"r": "UK", "v": 10}, {"r": "UK", "v": 10},
            {"r": "UK", "v": 30}, {"r": "UK", "v": None},
        ])
        async with factory() as db:
            measure = await db.get(Measure, ids.root_measure)
            measure.default_agg = aggregation
            measure.is_additive = False
            await db.flush()
            snapshot = await snapshot_model(ids.root_model, db)
            version = await db.get(ModelVersion, ids.root_version)
            version.snapshot_json = snapshot
            # A divergent draft proves execute_query consumes the deployment.
            measure.default_agg = "sum"
            await db.commit()
            oracle = (await db.execute(text(
                f'SELECT PERCENTILE_CONT(:fraction) WITHIN GROUP (ORDER BY value) '
                f'FROM "{schema}".phase3_orders_fact'
            ), {"fraction": fraction})).scalar_one()
            assert oracle == expected
        invalidate(ids.root_model)
        call = {
            "model_id": str(ids.root_model), "measures": ["value"], "dimensions": [],
            "where": [], "having": [], "sort": [], "limit": 100,
        }
        if having_operator:
            call["having"] = [{"name": "value", "op": having_operator, "value": 20}]
        agent_home = Path(__file__).resolve().parents[3] / "agent-service"
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-c", _AGENT_QUANTILE_QUERY_PROCESS,
            json.dumps({"schema": schema, "call": call}),
            cwd=agent_home,
            env={**os.environ, "PYTHONPATH": str(agent_home.parents[1])},
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            request_line = await asyncio.wait_for(process.stdout.readline(), 30)
            if not request_line:
                diagnostic = (await process.stderr.read()).decode().replace(_CATALOG_URL, "<protected DSN>")
                pytest.fail(f"Agent process exited before the router request: {diagnostic}")
            packet = json.loads(request_line)
            request_body = packet["request"]
            assert request_body["client_kind"] == "agent"
            assert request_body["protocol"] == "jdbc"
            response = await _execute(
                factory, ids, principal=None, request=routes.ExecuteRequest(**request_body),
            )
            tree = sqlglot.parse_one(request_body["raw_query"], read="postgres")
            quantiles = list(tree.find_all(exp.PercentileCont))
            assert len(quantiles) == (2 if having_operator else 1)
            assert all(float(quantile.this.this) == fraction for quantile in quantiles)
            process.stdin.write((json.dumps(response.model_dump(mode="json")) + "\n").encode())
            await process.stdin.drain()
            result = json.loads(await asyncio.wait_for(process.stdout.readline(), 30))["result"]
            await asyncio.wait_for(process.wait(), 30)
            assert process.returncode == 0
            visible = (not having_operator or (expected > 20 if having_operator == "gt" else expected < 20))
            assert len(result["rows"]) == int(visible)
            if visible:
                assert Decimal(str(result["rows"][0]["value"])) == Decimal(str(oracle))
            assert result["route_type"] == "source"
            assert result["receipt_id"]
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()


def _qtb_rounded(rows):
    return [
        {key: (Decimal(str(value)).quantize(Decimal("0.0001"))
               if isinstance(value, (int, float, Decimal)) else value)
         for key, value in row.items()}
        for row in rows
    ]


@pytest.mark.parametrize("case", sorted(_QT_B_CASES))
async def test_agent_analytic_expressions_run_governed_with_lineage(case):
    raw_query, expected = _QT_B_CASES[case]
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add")
        response = await _execute(
            factory, ids, principal=None,
            request=routes.ExecuteRequest(
                model_id=str(ids.root_model), protocol="jdbc", client_kind="agent",
                raw_query=raw_query,
            ),
        )
        assert _qtb_rounded(response.rows) == expected
        lineage = {(item["model_id"], item["column_id"])
                   for item in response.bound_source_columns or []}
        assert (str(ids.root_model), str(ids.root_value)) in lineage
        assert response.receipt_id


async def _restrict_root_region_column(factory, ids: SimpleNamespace) -> uuid.UUID:
    """A member Persona whose data tag restricts the root region column (CLS)."""
    persona_id, tag_id = uuid.uuid4(), uuid.uuid4()
    async with factory() as db:
        db.add(Persona(id=persona_id, model_id=ids.root_model, name="Phase 3 no region",
                       slug=f"phase3-no-region-{persona_id.hex[:8]}", audience_roles=["member"]))
        db.add(DataTag(id=tag_id, model_id=ids.root_model, tag_name=f"phase3-region-{tag_id.hex[:8]}"))
        db.add(PersonaTagRestriction(persona_id=persona_id, data_tag_id=tag_id))
        db.add(UserAccessBinding(id=uuid.uuid4(), user_identity="phase3-user", role="viewer",
                                 project_id=ids.project, model_id=None))
        await db.flush()
        await db.execute(data_tag_columns.insert().values(tag_id=tag_id, model_column_id=ids.root_region))
        await db.commit()
    return persona_id


@pytest.mark.parametrize("raw_query", [
    'SELECT "region", SUM("value") AS v FROM "phase3orders" GROUP BY "region"',
    'SELECT COUNT(DISTINCT "region") AS n FROM "phase3orders"',
    'SELECT SUM("value") / NULLIF(COUNT(DISTINCT "region"), 0) AS r FROM "phase3orders"',
    'SELECT SUM(CASE WHEN "region" = \'EMEA\' THEN "value" ELSE 0 END) AS v FROM "phase3orders"',
    'SELECT SUM(CASE WHEN "region" = \'EMEA\' THEN "value" ELSE 0 END) / NULLIF(SUM("value"), 0) AS r FROM "phase3orders"',
    'SELECT MAX(CASE WHEN "region" = \'EMEA\' THEN 1 ELSE 0 END) AS f FROM "phase3orders"',
    'SELECT STDDEV(LENGTH("region")) AS s FROM "phase3orders"',
    "SELECT SUM(value) FILTER (WHERE region = 'EMEA') AS v FROM phase3orders",
])
async def test_cls_restricted_dimension_inside_an_aggregate_expression_is_refused(raw_query):
    """Bug-10460 and Bug-14106: a dimension the Persona may not read cannot be
    used inside a governed expression (e.g. per-distinct-member ratios)."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add")
        persona_id = await _restrict_root_region_column(factory, ids)
        principal = Principal(user_identity=_USER, roles=frozenset({"member"}))
        async with factory() as db:
            persona = await db.get(Persona, persona_id)
            current_user = CurrentUser(
                user_id="phase3-user", tenant_id=_TENANT, email=_USER,
                role="member", roles=["member"], raw_token="phase3-token",
            )
            request = routes.ExecuteRequest(
                model_id=str(ids.root_model), protocol="jdbc", force_route="source",
                raw_query=raw_query, persona_id=str(persona_id),
            )
            with pytest.raises(HTTPException) as denied:
                # The public route resolves the Persona first; pass it the same way.
                await routes._handle_execute(
                    request,
                    db, user_identity=_USER, principal=principal, current_user=current_user,
                    service_scope_verified=True, tenant_id=_TENANT,
                    persona_id=str(persona_id), persona=persona,
                )
            assert denied.value.status_code in (403, 422), denied.value.detail
            with pytest.raises(HTTPException) as explain_denied:
                await routes._handle_explain(
                    request, db, principal=principal, current_user=current_user,
                    persona_id=str(persona_id), persona=persona,
                )
            assert explain_denied.value.status_code in (403, 422), explain_denied.value.detail


async def test_hidden_aggregate_filter_column_is_refused_before_source(monkeypatch):
    """Bug-14106."""
    from src.execution import dispatcher

    statement = "SELECT SUM(value) FILTER (WHERE region = 'EMEA') AS total FROM phase3orders"
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add")
        async with factory() as db:
            column = await db.get(ModelColumn, ids.root_region)
            column.is_hidden, column.hidden_reason = True, "manual"
            version = await db.get(ModelVersion, ids.root_version)
            version.snapshot_json = await snapshot_model(ids.root_model, db)
            await db.commit()
        invalidate(ids.root_model)

        run_source = AsyncMock(side_effect=AssertionError("A refused query must not execute"))
        monkeypatch.setattr(dispatcher, "execute_routed_query", run_source)
        request = routes.ExecuteRequest(
            model_id=str(ids.root_model), raw_query=statement, force_route="source",
        )
        with pytest.raises(HTTPException) as denied:
            await _execute(factory, ids, principal=None, request=request)
        assert denied.value.status_code in (403, 422)
        async with factory() as db:
            reset_request_pins()
            with pytest.raises(HTTPException) as explain_denied:
                await routes._handle_explain(request, db)
            assert explain_denied.value.status_code in (403, 422), explain_denied.value.detail
        run_source.assert_not_awaited()


async def test_permitted_aggregate_expressions_over_a_dimension_answer_with_receipt():
    """Bug-10460: the same forms answer for a caller allowed to use the column,
    with correct values and a receipt (previously HTTP 500 at the receipt)."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add")
        # Root rows: EMEA 8 + 4, APAC 100 -> 2 distinct regions, total 112.
        cases = [
            ("SELECT SUM(value) FILTER (WHERE region = 'EMEA') AS v FROM phase3orders",
             "v", Decimal("12")),
            ('SELECT SUM("value") / NULLIF(COUNT(DISTINCT "region"), 0) AS r FROM "phase3orders"',
             "r", Decimal("56")),
            ('SELECT SUM(CASE WHEN "region" = \'EMEA\' THEN "value" ELSE 0 END) AS v FROM "phase3orders"',
             "v", Decimal("12")),
            ('SELECT SUM(CASE WHEN "region" = \'EMEA\' THEN "value" ELSE 0 END) / NULLIF(SUM("value"), 0) AS r '
             'FROM "phase3orders"', "r", Decimal("0.1071")),
        ]
        for raw_query, column, expected in cases:
            response = await _execute(
                factory, ids, principal=None,
                request=routes.ExecuteRequest(
                    model_id=str(ids.root_model), protocol="jdbc", force_route="source",
                    raw_query=raw_query,
                ),
            )
            value = Decimal(str(response.rows[0][column]))
            assert value.quantize(expected) == expected, raw_query
            assert response.receipt_id, raw_query


async def _allow_list_persona(
    factory, ids: SimpleNamespace, *, dimension_ids, measure_ids, bind_user: bool = True,
) -> uuid.UUID:
    """A member Persona with explicit measure and dimension allow-lists."""
    persona_id = uuid.uuid4()
    async with factory() as db:
        db.add(Persona(id=persona_id, model_id=ids.root_model, name=f"Phase 3 allow-list {persona_id.hex[:8]}",
                       slug=f"phase3-allow-{persona_id.hex[:8]}", audience_roles=["member"],
                       included_measure_ids=[str(m) for m in measure_ids],
                       included_dimension_ids=[str(d) for d in dimension_ids],
                       included_hierarchy_ids=[], default_filters={},
                       # No row rule applies to a member; bypass keeps the known answers
                       # about allow-lists, not row scope.
                       bypass_row_security=True))
        if bind_user:
            db.add(UserAccessBinding(id=uuid.uuid4(), user_identity="phase3-user", role="viewer",
                                     project_id=ids.project, model_id=None))
        await db.commit()
    return persona_id


async def _execute_as_persona(factory, ids: SimpleNamespace, persona_id: uuid.UUID, raw_query: str):
    principal = Principal(user_identity=_USER, roles=frozenset({"member"}))
    async with factory() as db:
        reset_request_pins()
        persona = await db.get(Persona, persona_id)
        current_user = CurrentUser(
            user_id="phase3-user", tenant_id=_TENANT, email=_USER,
            role="member", roles=["member"], raw_token="phase3-token",
        )
        response = await routes._handle_execute(
            routes.ExecuteRequest(
                model_id=str(ids.root_model), protocol="jdbc", force_route="source",
                raw_query=raw_query, persona_id=str(persona_id),
            ),
            db, user_identity=_USER, principal=principal, current_user=current_user,
            service_scope_verified=True, tenant_id=_TENANT,
            persona_id=str(persona_id), persona=persona,
        )
        await db.commit()
        return response


@pytest.mark.parametrize("raw_query", [
    'SELECT "region", SUM("value") AS v FROM "phase3orders" GROUP BY "region"',
    'SELECT COUNT(DISTINCT "region") AS n FROM "phase3orders"',
    'SELECT SUM("value") / NULLIF(COUNT(DISTINCT "region"), 0) AS r FROM "phase3orders"',
    'SELECT SUM(CASE WHEN "region" = \'EMEA\' THEN "value" ELSE 0 END) AS v FROM "phase3orders"',
    'SELECT SUM("value") AS v FROM "phase3orders" WHERE "region" = \'EMEA\'',
    'SELECT SUM("value") AS v FROM "phase3orders" WHERE UPPER("region") = \'EMEA\'',
    'SELECT "value" FROM "phase3orders" ORDER BY "region"',
])
async def test_dimension_outside_the_persona_allow_list_is_refused_in_every_role(raw_query):
    """Bug-10461: a dimension outside the Persona's dimension allow-list cannot be
    read inside an aggregate, in a filter or in ORDER BY — not only projected."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add")
        # The dimension allow-list excludes region (the only root dimension); no
        # measure allow-list, so only the dimension allow-list can refuse.
        persona_id = await _allow_list_persona(
            factory, ids, dimension_ids=[uuid.uuid4()], measure_ids=[],
        )
        with pytest.raises(HTTPException) as denied:
            await _execute_as_persona(factory, ids, persona_id, raw_query)
        assert denied.value.status_code == 403, denied.value.detail


async def test_dimension_allow_list_permits_allowed_forms_and_count_distinct():
    """Bug-10461: permitted forms still answer; a measure allow-list no longer
    refuses COUNT(DISTINCT <allowed dimension>)."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add")
        without_region = await _allow_list_persona(
            factory, ids, dimension_ids=[uuid.uuid4()], measure_ids=[ids.root_measure],
        )
        response = await _execute_as_persona(
            factory, ids, without_region, 'SELECT SUM("value") AS v FROM "phase3orders"',
        )
        assert response.rows[0]["v"] is not None, response.rows
        assert Decimal(str(response.rows[0]["v"])) == Decimal("112")
        with_region = await _allow_list_persona(
            factory, ids, dimension_ids=[ids.root_dimension], measure_ids=[ids.root_measure],
            bind_user=False,
        )
        # Root rows: EMEA 8 + 4, APAC 100 -> 2 distinct regions, total 112.
        for raw_query, column, expected in [
            ('SELECT SUM("value") / NULLIF(COUNT(DISTINCT "region"), 0) AS r FROM "phase3orders"',
             "r", Decimal("56")),
            ('SELECT SUM("value") AS v FROM "phase3orders" WHERE "region" = \'EMEA\'', "v", Decimal("12")),
        ]:
            response = await _execute_as_persona(factory, ids, with_region, raw_query)
            assert Decimal(str(response.rows[0][column])).quantize(expected) == expected, raw_query


async def _add_value_band_hierarchy(factory, ids: SimpleNamespace) -> uuid.UUID:
    """A hierarchy whose one level is keyed on the ``value`` column, which no
    dimension exposes."""
    hierarchy_id = uuid.uuid4()
    async with factory() as db:
        db.add(HierarchyDefinition(id=hierarchy_id, model_id=ids.root_model,
                                   name="Value bands", type="explicit",
                                   dimension_kind="entity"))
        await db.flush()
        db.add(HierarchyLevel(id=uuid.uuid4(), hierarchy_id=hierarchy_id, name="value_band",
                              ordinal=0, key_attribute_id=ids.root_value,
                              key_attribute_source="physical_column"))
        await db.flush()
        version = await db.get(ModelVersion, ids.root_version)
        version.snapshot_json = await snapshot_model(ids.root_model, db)
        await db.commit()
    invalidate(ids.root_model)
    return hierarchy_id


@pytest.mark.parametrize("raw_query", [
    'SELECT "value_band", SUM("value") AS v FROM "phase3orders" GROUP BY "value_band"',
    'SELECT COUNT(DISTINCT "value_band") AS n FROM "phase3orders"',
    'SELECT SUM(CASE WHEN "value_band" = 8 THEN "value" ELSE 0 END) AS v FROM "phase3orders"',
    'SELECT SUM("value") AS v FROM "phase3orders" WHERE "value_band" = 8',
    'SELECT "region" FROM "phase3orders" ORDER BY "value_band"',
])
async def test_hierarchy_level_outside_the_dimension_allow_list_is_refused_in_every_role(raw_query):
    """Bug-10523 (owner decision A): with a dimension allow-list and no hierarchy
    listed, a hierarchy level whose key attribute backs no included dimension is
    refused in every role Bug-10461 covers."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add")
        await _add_value_band_hierarchy(factory, ids)
        persona_id = await _allow_list_persona(
            factory, ids, dimension_ids=[ids.root_dimension], measure_ids=[],
        )
        with pytest.raises(HTTPException) as denied:
            await _execute_as_persona(factory, ids, persona_id, raw_query)
        assert denied.value.status_code == 403, denied.value.detail


async def test_listed_hierarchy_grants_its_levels_under_a_dimension_allow_list():
    """Bug-10523: an explicitly listed hierarchy still grants its levels."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add")
        hierarchy_id = await _add_value_band_hierarchy(factory, ids)
        persona_id = await _allow_list_persona(
            factory, ids, dimension_ids=[ids.root_dimension], measure_ids=[],
        )
        async with factory() as db:
            persona = await db.get(Persona, persona_id)
            persona.included_hierarchy_ids = [str(hierarchy_id)]
            await db.commit()
        response = await _execute_as_persona(
            factory, ids, persona_id,
            'SELECT "region" FROM "phase3orders" ORDER BY "value_band"',
        )
        assert sorted(r["region"] for r in response.rows) == ["APAC", "EMEA", "EMEA"]


@pytest.mark.parametrize("foreign_operands", [False, True])
async def test_grouped_composite_refusal_names_the_unshared_field_and_home_model(foreign_operands):
    async with _isolated_catalog() as (factory, schema):
        if foreign_operands:
            ids = await _seed(factory, schema, operator="sum", operand_count=3, output_shape="row_aligned")
            await _add_foreign_home_measure(factory, ids)
            measure_name = "payback"
            changed_model, changed_version = ids.other_model, ids.other_version
        else:
            ids = await _seed_same_model_sales_budget(factory, schema)
            await _clear_published_semantic_programs(factory, ids)
            await _add_variance_composite(factory, ids)
            measure_name = "variance"
            changed_model, changed_version = ids.root_model, ids.root_version
        async with factory() as db:
            result = await db.execute(delete(FactGroupDimensionBinding).where(
                FactGroupDimensionBinding.fact_group_id == ids.other_group,
            ))
            assert result.rowcount > 0
            version = await db.get(ModelVersion, changed_version)
            version.snapshot_json = await snapshot_model(changed_model, db)
            await db.commit()
        invalidate(changed_model)
        with pytest.raises(HTTPException) as refused:
            await _execute(
                factory, ids,
                principal=_ADMIN_PRINCIPAL,
                request=routes.ExecuteRequest(
                    model_id=str(ids.root_model), protocol="jdbc", force_route="source",
                    raw_query=(
                        f'SELECT "shared_region", SUM("{measure_name}") FROM "phase3orders" '
                        'GROUP BY "shared_region"'
                    ),
                ),
            )
        assert refused.value.status_code == 422
        detail = str(refused.value.detail)
        assert "shared_region" in detail
        assert "Phase 3 orders" in detail
        assert "Phase 3 payments" not in detail
        assert "plan is malformed" not in detail


async def test_composite_measure_is_visible_only_when_added_to_the_persona():
    """Lane 4, decision 4: the persona allow-list gates the composite measure itself.

    The persona lists both operand measures but not `variance`: refused. With
    `variance` added it answers 7 for 2024/101 (12 - 5).
    """
    from shared.db.models import Persona

    async with _isolated_catalog() as (factory, schema):
        ids = await _seed_same_model_sales_budget(factory, schema)
        await _clear_published_semantic_programs(factory, ids)
        await _add_variance_composite(factory, ids)
        persona_id = await _create_same_model_restricted_persona(factory, ids)
        request = routes.ExecuteRequest(
            model_id=str(ids.root_model), protocol="jdbc", force_route="source",
            persona_id=str(persona_id),
            raw_query=(
                'SELECT "shared_period", "shared_region", SUM("variance") AS "variance" '
                'FROM "phase3orders" WHERE "shared_region" = 101 '
                'GROUP BY "shared_period", "shared_region"'
            ),
        )

        async def run():
            async with factory() as db:
                reset_request_pins()
                persona = await db.get(Persona, persona_id)
                user = CurrentUser(user_id="phase3-user", tenant_id=_TENANT, email=_USER,
                                   role="member", roles=["member"], raw_token="phase3-token")
                response = await routes._handle_execute(
                    request, db, user_identity=_USER,
                    principal=Principal(user_identity=_USER, roles=frozenset({"member"})),
                    current_user=user, service_scope_verified=True,
                    persona_id=str(persona_id), persona=persona, tenant_id=_TENANT,
                )
                await db.commit()
                return response

        with pytest.raises(HTTPException) as denied:
            await run()
        assert denied.value.status_code == 403
        async with factory() as db:
            persona = await db.get(Persona, persona_id)
            variance_id = (await db.execute(
                select(Measure.id).where(Measure.model_id == ids.root_model, Measure.name == "variance")
            )).scalar_one()
            persona.included_measure_ids = [*persona.included_measure_ids, str(variance_id)]
            await db.commit()
        allowed = await run()
        assert allowed.rows == [{"shared_period": 2024, "shared_region": 101, "variance": Decimal("7.00")}]


async def test_multifact_field_surface_binds_each_native_and_composite_without_execution():
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed_same_model_sales_budget(factory, schema)
        await _add_variance_composite(factory, ids)
        user = CurrentUser(
            user_id="phase3-user", tenant_id=_TENANT, email=_USER,
            role="tenant_admin", roles=["tenant_admin"], raw_token="phase3-token",
        )

        async def tenant_db(_tenant):
            async with factory() as db:
                reset_request_pins()
                yield db

        async def authorized_model(db, _user, *, model_id, **_kwargs):
            return await db.get(Model, uuid.UUID(model_id))

        patch = pytest.MonkeyPatch()
        routes._field_surface_cache.clear()
        patch.setattr('shared.db.session.get_tenant_db', tenant_db)
        patch.setattr('shared.auth.project_access.load_authorized_model', authorized_model)
        resolve_persona = AsyncMock(return_value=None)
        patch.setattr(qr_persona_gate, "resolve_execution_persona", resolve_persona)
        try:
            surface = await routes.model_field_surface(
                str(ids.root_model), current_user=user,
            )
            async with factory() as db:
                variance_id = (await db.execute(select(Measure.id).where(
                    Measure.model_id == ids.root_model, Measure.name == "variance",
                ))).scalar_one()
                restricted = Persona(
                    id=uuid.uuid4(), model_id=ids.root_model,
                    name="Native only", slug="native_only",
                    audience_roles=["member"],
                    included_measure_ids=[str(ids.root_measure), str(ids.other_measure)],
                    included_dimension_ids=[], included_hierarchy_ids=[],
                    default_filters={}, bypass_row_security=False,
                )
                db.add(restricted)
                await db.commit()
            resolve_persona.return_value = restricted
            restricted_surface = await routes.model_field_surface(
                str(ids.root_model), current_user=user,
            )
        finally:
            patch.undo()
            routes._field_surface_cache.clear()
        assert {str(ids.root_measure), str(ids.other_measure)} <= set(surface.measures)
        assert {"actual_sales", "budget", "variance"} <= set(surface.measure_names)
        assert {str(ids.root_measure), str(ids.other_measure)} <= set(restricted_surface.measures)
        assert str(variance_id) not in restricted_surface.measures


async def test_bug10288_headless_listing_names_only_fields_the_persona_binds():
    """Bug-10288: the headless listings name only fields the caller's persona
    binds, as decided by the router's field surface, and execution agrees.
    Bug-11238: ``region`` is also the column of a distinct count the first
    persona does not include. That measure is withheld and refused; the
    dimension is not taken away with it."""
    from src.api import headless

    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add")
        region_values = uuid.uuid4()
        async with factory() as db:
            db.add(Measure(
                id=region_values, model_id=ids.root_model, name="region_values",
                measure_type="standard", data_type="integer",
                default_agg="count_distinct", source_column_id=ids.root_region,
            ))
            value_only, with_regions = (
                Persona(
                    id=uuid.uuid4(), model_id=ids.root_model, name=name, slug=name.lower(),
                    audience_roles=["member"], included_measure_ids=measure_ids,
                    included_dimension_ids=[], included_hierarchy_ids=[],
                    default_filters={}, bypass_row_security=False,
                )
                for name, measure_ids in (
                    ("ValueOnly", [str(ids.root_measure)]),
                    ("WithRegions", [str(ids.root_measure), str(region_values)]),
                )
            )
            db.add_all([value_only, with_regions])
            await db.flush()
            version = await db.get(ModelVersion, ids.root_version)
            version.snapshot_json = await snapshot_model(ids.root_model, db)
            model = await db.get(Model, ids.root_model)
            model.deploy_epoch += 1
            await db.commit()
        invalidate(ids.root_model)
        user = CurrentUser(
            user_id="phase3-user", tenant_id=_TENANT, email=_USER,
            role="viewer", roles=["viewer"], raw_token="phase3-token",
        )

        async def tenant_db(_tenant):
            async with factory() as db:
                reset_request_pins()
                yield db

        persona_mock = AsyncMock()
        patch = pytest.MonkeyPatch()
        routes._field_surface_cache.clear()
        patch.setattr(headless, "get_tenant_db", tenant_db)
        async def authorized_model(db, _user, *, model_id, **_kwargs):
            return await db.get(Model, uuid.UUID(model_id))

        patch.setattr(headless, "load_authorized_model", authorized_model)
        patch.setattr(headless, "resolve_execution_persona", persona_mock)

        async def listed(persona):
            persona_mock.return_value = persona
            dimensions = await headless.list_dimensions(
                str(ids.root_model), current_user=user, persona_id=None,
            )
            measures = await headless.list_measures(
                str(ids.root_model), current_user=user, persona_id=None,
            )
            return {d.id for d in dimensions}, {m.id for m in measures}

        try:
            narrow_dims, narrow_measures = await listed(value_only)
            wide_dims, wide_measures = await listed(with_regions)
            # Execution agrees: the narrow persona groups by region and is
            # refused the distinct count it does not include.
            by_region = await _execute_as_persona(
                factory, ids, value_only.id,
                'SELECT "region", SUM("value") AS v FROM "phase3orders" GROUP BY "region"',
            )
            with pytest.raises(HTTPException) as refused:
                await _execute_as_persona(
                    factory, ids, value_only.id,
                    'SELECT SUM("region_values") AS n FROM "phase3orders"',
                )
            assert refused.value.status_code == 403
        finally:
            patch.undo()
            routes._field_surface_cache.clear()
        assert by_region.columns == ["region", "v"]  # answered, not refused
        assert str(ids.root_dimension) in narrow_dims
        assert narrow_measures == {str(ids.root_measure)}
        assert str(ids.root_dimension) in wide_dims
        assert {str(ids.root_measure), str(region_values)} <= wide_measures


async def test_home_operand_composite_and_ordinary_unquoted_total_reach_independent_path():
    """The demo's unquoted home-operand grand total gets two governed receipts."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed_same_model_sales_budget(factory, schema)
        await _clear_published_semantic_programs(factory, ids)
        await _add_variance_composite(factory, ids)
        response = await _execute(
            factory, ids,
            principal=_ADMIN_PRINCIPAL,
            request=routes.ExecuteRequest(
                model_id=str(ids.root_model), protocol="jdbc", force_route="source",
                raw_query=(
                    "SELECT SUM(variance) AS variance, "
                    "SUM(actual_sales) AS actual_sales FROM phase3orders"
                ),
            ),
        )
        assert response.rows == [{
            "variance": Decimal("100.00"), "actual_sales": Decimal("112.00"),
        }]
        assert response.column_roles == {"variance": "measure", "actual_sales": "measure"}
        assert len(response.part_receipt_ids or []) == 2
        for part_receipt_id in response.part_receipt_ids:
            await _assert_receipt_read_recent_compare(factory, ids, part_receipt_id)
        async with factory() as db:
            receipts = (await db.execute(select(ExecutionReceipt).where(
                ExecutionReceipt.receipt_id.in_(
                    [uuid.UUID(value) for value in response.part_receipt_ids]
                )
            ))).scalars().all()
            assert len(receipts) == 2


async def test_ai_disclosure_uses_executed_column_after_undeployed_draft_remap():
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add")
        first = await _execute(factory, ids, principal=None, request=_ordinary_request(ids))
        assert first.rows == [{"value": Decimal("112.00")}]
        assert first.bound_source_columns == [
            {"model_id": str(ids.root_model), "column_id": str(ids.root_value)}
        ]
        tag_id = uuid.uuid4()
        async with factory() as db:
            db.add(DataTag(
                id=tag_id, model_id=ids.root_model, tag_name="sensitive-source",
            ))
            await db.flush()
            await db.execute(data_tag_columns.insert().values(
                tag_id=tag_id, model_column_id=ids.root_value,
            ))
            measure = await db.get(Measure, ids.root_measure)
            measure.source_column_id = ids.root_region  # draft only; no deploy
            await db.commit()
        second = await _execute(factory, ids, principal=None, request=_ordinary_request(ids))
        assert second.rows == first.rows
        assert second.bound_source_columns == first.bound_source_columns
        async with factory() as db:
            assert not await result_values_may_reach_ai(db, second.bound_source_columns)
            await db.execute(delete(data_tag_columns).where(
                data_tag_columns.c.tag_id == tag_id,
            ))
            await db.commit()
        async with factory() as db:
            assert await result_values_may_reach_ai(db, second.bound_source_columns)


async def test_same_model_sales_budget_without_semantic_program_composes_known_answer():
    """Ordinary JDBC across separate FactGroups needs no published SemanticProgram."""
    captured_queries: list[str] = []
    execute_routed_query = routes.execute_routed_query

    async def capture_child_query(bound, decision, db):
        captured_queries.append(decision.rewritten_query)
        return await execute_routed_query(bound, decision, db)

    async with _isolated_catalog() as (factory, schema):
        ids = await _seed_same_model_sales_budget(factory, schema)
        await _clear_published_semantic_programs(factory, ids)
        monkeypatch = pytest.MonkeyPatch()
        monkeypatch.setattr(qr_routed_execution, "execute_routed_query", capture_child_query)
        try:
            response = await _execute(
                factory,
                ids,
                principal=_ADMIN_PRINCIPAL,
                request=routes.ExecuteRequest(
                    model_id=str(ids.root_model),
                    raw_query=(
                        'SELECT "shared_period", "shared_region", '
                        'SUM("actual_sales") AS "actual_sales", '
                        'SUM("budget") AS "budget" '
                        'FROM "phase3orders" '
                        'WHERE "shared_region" = 101 '
                        'GROUP BY "shared_period", "shared_region" '
                        'ORDER BY "shared_period", "shared_region" '
                        'LIMIT 10 OFFSET 0'
                    ),
                    protocol="jdbc",
                    force_route="source",
                ),
            )
        finally:
            monkeypatch.undo()

        assert response.route_type == "composite"
        assert response.columns == [
            "shared_period",
            "shared_region",
            "actual_sales",
            "budget",
        ]
        assert response.rows == [{
            "shared_period": 2024,
            "shared_region": 101,
            "actual_sales": Decimal("12.00"),
            "budget": Decimal("5.00"),
        }]
        assert response.rows_returned == 1
        await _assert_receipt_read_recent_compare(factory, ids, response.receipt_id)
        async with factory() as db:
            reset_request_pins()
            user = CurrentUser(
                user_id="phase3-user", tenant_id=_TENANT, email=_USER,
                role="tenant_admin", roles=["tenant_admin"], raw_token="phase3-token",
            )
            request = routes.ExecuteRequest(
                model_id=str(ids.root_model), protocol="jdbc", force_route="source",
                raw_query=(
                    'SELECT "shared_period", "shared_region", '
                    'SUM("actual_sales") AS "actual_sales", SUM("budget") AS "budget" '
                    'FROM "phase3orders" WHERE "shared_region" = 101 '
                    'GROUP BY "shared_period", "shared_region"'
                ),
            )
            async def no_source_execution(*_args, **_kwargs):
                raise AssertionError("planning executed a source query")
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(qr_routed_execution, "execute_routed_query", no_source_execution)
                explained = await routes._handle_explain(
                    request, db,
                    principal=_ADMIN_PRINCIPAL,
                    current_user=user,
                )
                validated = await routes._handle_validate(
                    request, db,
                    principal=_ADMIN_PRINCIPAL,
                    current_user=user,
                )
            assert explained.route_type == "composite"
            assert explained.rewritten_query is None
            assert explained.requested_measures == ["actual_sales", "budget"]
            assert len(explained.composition_steps) == 2
            assert all(step["rewritten_query"] for step in explained.composition_steps)
            assert validated.ok is True
            assert validated.requested_measures == ["actual_sales", "budget"]
        assert len(captured_queries) == 2
        order_queries = [
            query for query in captured_queries if "phase3_orders_fact" in query
        ]
        budget_queries = [
            query for query in captured_queries if "phase3_payments_fact" in query
        ]
        assert len(order_queries) == len(budget_queries) == 1
        assert "phase3_payments_fact" not in order_queries[0]
        assert "phase3_orders_fact" not in budget_queries[0]

        receipt = await _read_runtime_parent_receipt(response, ids)
        assert receipt.payload["request"]["measure_names"] == [
            "actual_sales",
            "budget",
        ]
        binding_columns = receipt.payload["binding"]["output"]["columns"]
        assert [column["name"] for column in binding_columns] == [
            "actual_sales",
            "budget",
        ]
        assert binding_columns[0]["source"]["measure_id"] == str(ids.root_measure)
        assert binding_columns[1]["source"]["measure_id"] == str(ids.other_measure)
        # Ephemeral ordinary plan — not the cleared published recipe id.
        assert receipt.payload["binding"]["semantic_program_id"] != str(ids.recipe)
        assert receipt.payload["request"].get("semantic_program_id") != str(ids.recipe)


async def test_same_model_sales_budget_composes_exact_filtered_known_answer():
    captured_queries: list[str] = []
    execute_routed_query = routes.execute_routed_query

    async def capture_child_query(bound, decision, db):
        captured_queries.append(decision.rewritten_query)
        return await execute_routed_query(bound, decision, db)

    async with _isolated_catalog() as (factory, schema):
        ids = await _seed_same_model_sales_budget(factory, schema)
        # Each child execution path must use only its declared fact-group
        # population.  The parent filter and window are applied only after
        # those governed child queries are composed.
        monkeypatch = pytest.MonkeyPatch()
        monkeypatch.setattr(qr_routed_execution, "execute_routed_query", capture_child_query)
        try:
            response = await _execute(
                factory,
                ids,
                principal=_ADMIN_PRINCIPAL,
                request=_sales_budget_request(ids),
            )
        finally:
            monkeypatch.undo()

        assert response.route_type == "composite"
        assert response.security_rules_applied == []
        assert response.columns == [
            "shared_period",
            "shared_region",
            "actual_sales",
            "budget",
            "variance",
        ]
        assert response.rows == [{
            "shared_period": 2024,
            "shared_region": 101,
            "actual_sales": Decimal("12.00"),
            "budget": Decimal("5.00"),
            "variance": Decimal("7.00"),
        }]
        assert response.rows_returned == 1
        assert response.truncated is False
        assert len(captured_queries) == 2
        order_queries = [
            query for query in captured_queries if "phase3_orders_fact" in query
        ]
        budget_queries = [
            query for query in captured_queries if "phase3_payments_fact" in query
        ]
        assert len(order_queries) == len(budget_queries) == 1
        assert "phase3_payments_fact" not in order_queries[0]
        assert "phase3_orders_fact" not in budget_queries[0]
        assert "phase3_orders_fact" in order_queries[0]
        assert "phase3_payments_fact" in budget_queries[0]
        assert all("LIMIT" not in query.upper() for query in captured_queries)
        assert all("OFFSET" not in query.upper() for query in captured_queries)
        assert all("JOIN" not in query.upper() for query in captured_queries)

        receipt = await _read_runtime_parent_receipt(response, ids)
        assert receipt.payload["request"]["dimension_names"] == [
            "shared_period",
            "shared_region",
        ]
        assert receipt.payload["request"]["measure_names"] == [
            "actual_sales",
            "budget",
            "variance",
        ]
        assert receipt.payload["request"]["filters"] == [{
            "dimension_name": "shared_region",
            "operator": "eq",
            "value": 101,
            "like_escape": None,
            "conformed_dimension_id": str(ids.conformed_region),
        }]
        # The record keeps the declared names of the sort, whatever case the statement used.
        assert receipt.payload["request"]["order_by"] == [
            ["shared_period", "asc"],
            ["shared_region", "asc"],
        ]
        assert receipt.payload["request"]["limit"] == 10
        assert receipt.payload["request"]["offset"] == 0
        assert receipt.payload["observation"]["columns"] == response.columns
        assert receipt.payload["observation"]["rows_returned"] == 1
        assert receipt.payload["binding"]["output"]["columns"] == [
            {
                "name": "actual_sales",
                "data_type": "NUMERIC",
                "source": {
                    "operand_id": str(ids.root_operand),
                    "measure_id": str(ids.root_measure),
                },
            },
            {
                "name": "budget",
                "data_type": "NUMERIC",
                "source": {
                    "operand_id": str(ids.other_operand),
                    "measure_id": str(ids.other_measure),
                },
            },
            {"name": "variance", "data_type": "NUMERIC", "source": None},
        ]


async def test_same_model_sales_budget_rolls_up_each_fact_group_to_period():
    captured_queries: list[str] = []
    execute_routed_query = routes.execute_routed_query

    async def capture_child_query(bound, decision, db):
        captured_queries.append(decision.rewritten_query)
        return await execute_routed_query(bound, decision, db)

    async with _isolated_catalog() as (factory, schema):
        ids = await _seed_same_model_sales_budget(factory, schema)
        monkeypatch = pytest.MonkeyPatch()
        monkeypatch.setattr(qr_routed_execution, "execute_routed_query", capture_child_query)
        try:
            response = await _execute(
                factory,
                ids,
                principal=_ADMIN_PRINCIPAL,
                request=_sales_budget_period_request(ids),
            )
        finally:
            monkeypatch.undo()

        assert response.route_type == "composite"
        assert response.columns == [
            "shared_period",
            "actual_sales",
            "budget",
            "variance",
        ]
        assert response.rows == [
            {
                "shared_period": 2024,
                "actual_sales": Decimal("12.00"),
                "budget": Decimal("5.00"),
                "variance": Decimal("7.00"),
            },
            {
                "shared_period": 2025,
                "actual_sales": Decimal("100.00"),
                "budget": Decimal("7.00"),
                "variance": Decimal("93.00"),
            },
        ]
        assert len(captured_queries) == 2
        assert all("GROUP BY" in query.upper() for query in captured_queries)
        assert all("region" not in query.casefold() for query in captured_queries)
        assert all(" JOIN " not in query.upper() for query in captured_queries)

        receipt = await _read_runtime_parent_receipt(response, ids)
        assert receipt.payload["request"]["dimension_names"] == ["shared_period"]
        assert receipt.payload["request"]["grain"] == ["shared_period"]
        assert receipt.payload["observation"]["columns"] == response.columns
        assert receipt.payload["binding"]["output"]["alignment"] == [{
            "conformed_dimension_id": str(ids.conformed_period),
            "grain_rank": 0,
            "semantic_key": "shared_period",
            "data_type": "INTEGER",
        }]


@pytest.mark.parametrize("program_kind", ["published", "ordinary", "composite"])
async def test_same_model_filtered_rollup_keeps_monthly_grain_and_population(program_kind):
    """Bug-11185: region restricts each operand without adding an output key."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed_same_model_sales_budget(factory, schema)
        if program_kind != "published":
            await _clear_published_semantic_programs(factory, ids)
            if program_kind == "composite":
                await _add_variance_composite(factory, ids)
        include_variance = program_kind != "ordinary"
        async with factory() as db:
            for table, period, region in (
                ("phase3_orders_fact", ids.root_period_column, "sales_region_key"),
                ("phase3_payments_fact", ids.other_period_column, "budget_region_code"),
            ):
                await db.execute(text(
                    f'UPDATE "{schema}"."{table}" SET "{period}" = '
                    f'CASE WHEN "{region}" = 101 THEN 202401 ELSE 202402 END'
                ))
            await db.execute(text(
                f'INSERT INTO "{schema}"."phase3_orders_fact" '
                f'("sales_region_key", "{ids.root_period_column}", value) '
                'VALUES (202, 202401, 50.00), (101, 202402, 9.00)'
            ))
            await db.execute(text(
                f'INSERT INTO "{schema}"."phase3_payments_fact" '
                f'("budget_region_code", "{ids.other_period_column}", value) '
                'VALUES (202, 202401, 20.00), (101, 202402, 4.00)'
            ))
            await db.commit()

        expected = {
            101: [(202401, "12.00", "5.00", "7.00"), (202402, "9.00", "4.00", "5.00")],
            202: [(202401, "50.00", "20.00", "30.00"), (202402, "100.00", "7.00", "93.00")],
        }
        input_ids_by_region = {}
        # Read both populations, then reuse the first: a warm second region
        # must never borrow the first region's secured operand results.
        for region in (101, 202, 101):
            response = await _execute(
                factory, ids,
                principal=_ADMIN_PRINCIPAL,
                request=_sales_budget_period_request(ids, region=region, force_route=None,
                                                    include_variance=include_variance),
            )
            assert response.route_type == "composite"
            assert response.columns == ["shared_period", "actual_sales", "budget"] + (
                ["variance"] if include_variance else []
            )
            assert response.rows == [
                {"shared_period": period, "actual_sales": Decimal(actual),
                 "budget": Decimal(budget), **({"variance": Decimal(variance)} if include_variance else {})}
                for period, actual, budget, variance in expected[region]
            ]
            # Independent source totals use the requested filter before
            # grouping, separately for each fact population.
            async with factory() as db:
                for table, period, field, output in (
                    ("phase3_orders_fact", ids.root_period_column, "sales_region_key", "actual_sales"),
                    ("phase3_payments_fact", ids.other_period_column, "budget_region_code", "budget"),
                ):
                    oracle = (await db.execute(text(
                        f'SELECT "{period}", SUM(value) FROM "{schema}"."{table}" '
                        f'WHERE "{field}" = :region GROUP BY "{period}" ORDER BY "{period}"'
                    ), {"region": region})).all()
                    assert [(row["shared_period"], row[output]) for row in response.rows] == oracle
            receipt = await _read_runtime_parent_receipt(response, ids)
            assert receipt.payload["request"]["dimension_names"] == ["shared_period"]
            assert receipt.payload["request"]["grain"] == ["shared_period"]
            assert receipt.payload["binding"]["output"]["alignment"] == [{
                "conformed_dimension_id": str(ids.conformed_period), "grain_rank": 0,
                "semantic_key": "shared_period", "data_type": "INTEGER",
            }]
            assert receipt.payload["request"]["filters"] == [{
                "dimension_name": "shared_region", "operator": "eq", "value": region,
                "like_escape": None, "conformed_dimension_id": str(ids.conformed_region),
            }]
            input_ids = {item["generation_id"] for item in receipt.payload["observation"]["generations"]}
            if region in input_ids_by_region:
                assert input_ids == input_ids_by_region[region]
            else:
                assert input_ids.isdisjoint(set().union(*input_ids_by_region.values()))
                input_ids_by_region[region] = input_ids
            await _assert_receipt_read_recent_compare(factory, ids, response.receipt_id)


@pytest.mark.parametrize("program_kind", ["published", "ordinary", "composite"])
async def test_filter_only_dimension_requires_declared_conformance(program_kind):
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed_same_model_sales_budget(factory, schema)
        async with factory() as db:
            db.add(Dimension(id=uuid.uuid4(), model_id=ids.root_model,
                             name="unshared_customer_id", source_column_id=ids.root_region))
            await db.flush()
            version = await db.get(ModelVersion, ids.root_version)
            version.snapshot_json = await snapshot_model(ids.root_model, db)
            await db.commit()
        invalidate(ids.root_model)
        if program_kind != "published":
            await _clear_published_semantic_programs(factory, ids)
            if program_kind == "composite":
                await _add_variance_composite(factory, ids)
        request = _sales_budget_period_request(ids, region=101, include_variance=program_kind != "ordinary")
        request.raw_query = request.raw_query.replace('WHERE "shared_region"', 'WHERE "unshared_customer_id"')
        with pytest.raises(HTTPException) as denied:
            await _execute(factory, ids, principal=None, request=request)
        assert denied.value.status_code == 422
        # A question written over the model's measures gets the fixed sentence
        # for measures asked by a field they do not go with; a published
        # program keeps its own refusal. Neither builds anything.
        assert denied.value.detail["error_type"] == (
            "composed_query_unsupported" if program_kind == "published"
            else "measures_not_available_by_dimensions"
        )
        assert await _published_runtime_generations(ids) == []


@pytest.mark.parametrize("restricted", ["sales_allow_list", "budget_allow_list", "sales_cls"])
async def test_filter_only_shared_dimension_binds_over_each_persona_surface(restricted):
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed_same_model_sales_budget(factory, schema)
        if restricted == "sales_cls":
            persona_id = await _restrict_root_region_column(factory, ids)
        else:
            omitted = ids.root_dimension if restricted == "sales_allow_list" else ids.other_dimension
            persona_id = await _allow_list_persona(
                factory, ids,
                dimension_ids=[item for item in (
                    ids.root_dimension, ids.other_dimension,
                    ids.root_period_dimension, ids.other_period_dimension,
                ) if item != omitted],
                measure_ids=[ids.root_measure, ids.other_measure],
            )
        request = _sales_budget_period_request(ids, region=101, persona_id=str(persona_id))
        with pytest.raises(HTTPException) as denied:
            await _execute_as_persona(factory, ids, persona_id, request.raw_query)
        assert denied.value.status_code == 403
        assert await _published_runtime_generations(ids) == []


@pytest.mark.parametrize("security_scope", ["rls", "default_filter"])
async def test_shared_dimension_filters_retain_each_models_governed_population(security_scope):
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="sub", output_shape="row_aligned")
        persona_id = None
        async with factory() as db:
            if security_scope == "rls":
                rule = await db.get(RowSecurityRule, ids.root_rule)
                rule.is_enabled = True
                rule.predicate_expression = "in('sales_region_key', '101')"
            else:
                persona_id = uuid.uuid4()
                db.add(Persona(id=persona_id, model_id=ids.root_model, name="Region 101",
                               slug=f"phase3-region-default-{persona_id.hex[:8]}",
                               audience_roles=["tenant_admin"], default_filters={str(ids.root_dimension): 101}))
            await db.commit()
        for region, expected in ((101, Decimal("9.00")), (202, None)):
            response = await _execute(
                factory, ids,
                principal=_ADMIN_PRINCIPAL,
                request=routes.ExecuteRequest(
                    model_id=str(ids.root_model), protocol="jdbc", force_route="source",
                    persona_id=str(persona_id) if persona_id else None,
                    raw_query=('SELECT "shared_region", SUM("combined_value") AS "combined_value" '
                               'FROM "phase3orders" '
                               f'WHERE "shared_region" = {region} GROUP BY "shared_region"'),
                ),
            )
            assert response.columns == ["shared_region", "combined_value"]
            assert response.rows == [{"shared_region": region, "combined_value": expected}]
            receipt = await _read_runtime_parent_receipt(response, ids)
            children = receipt.payload["children"]
            root = next(child["payload"] for child in children
                        if child["payload"]["scope"]["model_id"] == str(ids.root_model))
            if security_scope == "rls":
                assert str(ids.root_rule) in root["security"]["rule_ids"]
            else:
                assert root["security"]["default_filters"] == {str(ids.root_dimension): 101}


@pytest.mark.parametrize("region", [None, 101])
async def test_same_model_period_rollup_reuses_finer_sales_aggregate_exactly(region):
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed_same_model_sales_budget(factory, schema)
        source_response = await _execute(
            factory,
            ids,
            principal=_ADMIN_PRINCIPAL,
            request=_sales_budget_period_request(ids, force_route="source", region=region),
        )
        async with factory() as db:
            misses = (await db.execute(select(QueryMissLog).where(
                QueryMissLog.model_id == ids.root_model,
            ))).scalars().all()
            assert {tuple(miss.requested_measures) for miss in misses} == {
                ("actual_sales",), ("budget",),
            }
        aggregate_id = await _seed_sales_aggregate(factory, schema, ids)

        routed_children: list[dict[str, object]] = []
        route_query = routes.route_query

        async def capture_child_route(bound, db, **kwargs):
            decision = await route_query(bound, db, **kwargs)
            routed_children.append({
                "measure": bound.resolved_measures[0].name,
                "route_type": decision.route_type,
                "aggregate_id": decision.aggregate_id,
                "rewritten_query": decision.rewritten_query,
            })
            return decision

        monkeypatch = pytest.MonkeyPatch()
        monkeypatch.setattr('src.routing.router.route_query', capture_child_route)
        try:
            accelerated_response = await _execute(
                factory,
                ids,
                principal=Principal(
                    user_identity=_USER,
                    roles=frozenset({"tenant_admin"}),
                ),
                request=_sales_budget_period_request(ids, force_route=None, region=region),
            )
        finally:
            monkeypatch.undo()

        assert accelerated_response.columns == source_response.columns
        assert accelerated_response.rows == source_response.rows
        assert accelerated_response.rows_returned == source_response.rows_returned
        assert len(routed_children) == 2
        assert [item["measure"] for item in routed_children] == [
            "actual_sales",
            "budget",
        ]
        assert [item["route_type"] for item in routed_children] == [
            "aggregate",
            "source",
        ]
        assert routed_children[0]["aggregate_id"] == str(aggregate_id)
        assert routed_children[1]["aggregate_id"] is None
        sales_sql = str(routed_children[0]["rewritten_query"])
        assert f'"{schema}"."phase3_sales_aggregate_' in sales_sql
        assert 'SUM("actual_sales__sum")' in sales_sql
        assert 'GROUP BY "sales_period_key"' in sales_sql
        if region is None:
            assert "sales_region_key" not in sales_sql

        receipt = await _read_runtime_parent_receipt(accelerated_response, ids)
        child_routes = [child["payload"]["route"] for child in receipt.payload["children"]]
        assert [route["type"] for route in child_routes] == ["aggregate", "source"]
        assert child_routes[0]["aggregate_id"] == str(aggregate_id)
        assert child_routes[1]["aggregate_id"] is None


async def test_same_model_period_rollup_rejects_aggregate_without_period_grain():
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed_same_model_sales_budget(factory, schema)
        source_response = await _execute(
            factory,
            ids,
            principal=_ADMIN_PRINCIPAL,
            request=_sales_budget_period_request(ids, force_route="source"),
        )
        await _seed_sales_aggregate(
            factory,
            schema,
            ids,
            grain=("sales_region_key",),
        )

        routed_children: list[dict[str, object]] = []
        route_query = routes.route_query

        async def capture_child_route(bound, db, **kwargs):
            decision = await route_query(bound, db, **kwargs)
            routed_children.append({
                "measure": bound.resolved_measures[0].name,
                "route_type": decision.route_type,
                "aggregate_id": decision.aggregate_id,
                "aggregate_skipped_reasons": list(
                    decision.aggregate_skipped_reasons or []
                ),
            })
            return decision

        monkeypatch = pytest.MonkeyPatch()
        monkeypatch.setattr('src.routing.router.route_query', capture_child_route)
        try:
            fallback_response = await _execute(
                factory,
                ids,
                principal=Principal(
                    user_identity=_USER,
                    roles=frozenset({"tenant_admin"}),
                ),
                request=_sales_budget_period_request(ids, force_route=None),
            )
        finally:
            monkeypatch.undo()

        assert fallback_response.columns == source_response.columns
        assert fallback_response.rows == source_response.rows
        assert fallback_response.rows_returned == source_response.rows_returned
        assert [item["measure"] for item in routed_children] == [
            "actual_sales",
            "budget",
        ]
        assert [item["route_type"] for item in routed_children] == ["source", "source"]
        assert all(item["aggregate_id"] is None for item in routed_children)
        assert "grain_missing" in routed_children[0]["aggregate_skipped_reasons"]

        receipt = await _read_runtime_parent_receipt(fallback_response, ids)
        child_routes = [child["payload"]["route"] for child in receipt.payload["children"]]
        assert [route["type"] for route in child_routes] == ["source", "source"]
        assert all(route["aggregate_id"] is None for route in child_routes)


@pytest.mark.parametrize("filter_only", [False, True])
async def test_same_model_sales_budget_model_rls_owner_outside_group_fails_closed(filter_only):
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed_same_model_sales_budget(
            factory,
            schema,
            enable_rls=True,
        )
        # A policy that cannot bind to its declared dimension remains refused.
        # A valid policy owned solely by another group is now scoped there.
        async with factory() as db:
            rule = await db.get(RowSecurityRule, ids.root_rule)
            rule.predicate_expression = "in('unknown_region', '101')"
            await db.commit()
        with pytest.raises(HTTPException) as exc_info:
            await _execute(
                factory,
                ids,
                principal=Principal(
                    user_identity=_USER,
                    roles=frozenset({"tenant_admin"}),
                ),
                request=(_sales_budget_period_request(ids, region=202) if filter_only
                         else _sales_budget_request(ids, region=202)),
            )

        assert exc_info.value.status_code == 422
        detail = exc_info.value.detail
        message = detail.get("message", "") if isinstance(detail, dict) else str(detail)
        assert (
        "security owner" in message.casefold()
        or "does not hold every field of this question" in message.casefold()
        or "row-level security rule" in message.casefold()
    )

        runtime_engine = create_async_engine(_RUNTIME_URL, future=True)
        runtime_factory = async_sessionmaker(runtime_engine, expire_on_commit=False)
        try:
            async with runtime_factory() as runtime_db:
                receipts = list(
                    (
                        await runtime_db.execute(
                            select(ExecutionReceipt).where(
                                ExecutionReceipt.tenant_id == _TENANT,
                                ExecutionReceipt.project_id == ids.project,
                                ExecutionReceipt.model_id == ids.root_model,
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                published = list(
                    (
                        await runtime_db.execute(
                            select(WorkareaGeneration).where(
                                WorkareaGeneration.tenant_id == _TENANT,
                                WorkareaGeneration.project_id == ids.project,
                                WorkareaGeneration.state == "PUBLISHED",
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
            assert receipts == []
            assert published == []
        finally:
            await runtime_engine.dispose()


async def test_group_local_row_policies_serve_each_fact_and_govern_composite_values():
    """Bug-11150 and Bug-15433. Facts and composite operands each use their own row policies."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed_same_model_sales_budget(factory, schema, enable_rls=True)
        third_table, third_group, third_dim_col, third_value_col, third_dimension, third_measure = [uuid.uuid4() for _ in range(6)]
        policy_ids = [ids.root_rule, uuid.uuid4(), uuid.uuid4()]
        async with factory() as db:
            root_rule = await db.get(RowSecurityRule, ids.root_rule)
            root_rule.applies_to_roles = ["scoped_reader"]
            await db.execute(text(f'CREATE TABLE "{schema}".phase3_settlement_fact (settlement_region integer, value numeric(12,2))'))
            await db.execute(text(f'INSERT INTO "{schema}".phase3_settlement_fact VALUES (101, 11.00), (202, 13.00)'))
            db.add(ModelTable(id=third_table, model_id=ids.root_model, source_id=ids.root_source,
                              table_type="fact", alias="settlement", display_name="Settlements",
                              physical_name=f"{schema}.phase3_settlement_fact"))
            await db.flush()
            db.add_all([
                ModelColumn(id=third_dim_col, model_table_id=third_table, column_name="settlement_region", data_type="integer"),
                ModelColumn(id=third_value_col, model_table_id=third_table, column_name="value", data_type="numeric"),
                FactGroup(id=third_group, model_id=ids.root_model, name="Settlements", slug="settlements"),
            ])
            await db.flush()
            db.add_all([
                Dimension(id=third_dimension, model_id=ids.root_model, name="settlement_region", source_column_id=third_dim_col),
                Measure(id=third_measure, model_id=ids.root_model, name="settlement_amount", source_column_id=third_value_col,
                        measure_type="standard", default_agg="sum", data_type="numeric"),
                FactGroupTableBinding(id=uuid.uuid4(), fact_group_id=third_group, model_table_id=third_table),
                RowSecurityRule(id=policy_ids[1], model_id=ids.root_model, name="Budget rows", rule_type="role_predicate",
                                dimension_path="budget_region_code", predicate_expression="in('budget_region_code', '101')",
                                applies_to_roles=["scoped_reader"], is_enabled=True),
                RowSecurityRule(id=policy_ids[2], model_id=ids.root_model, name="Settlement rows", rule_type="role_predicate",
                                dimension_path="settlement_region", predicate_expression="in('settlement_region', '101')",
                                applies_to_roles=["scoped_reader"], is_enabled=True),
            ])
            await db.flush()
            version = await db.get(ModelVersion, ids.root_version)
            version.snapshot_json = await snapshot_model(ids.root_model, db)
            await db.commit()
        invalidate(ids.root_model)
        principal = Principal(_USER, roles=frozenset({"scoped_reader"}))
        cases = [
            ("sales_region_key", "actual_sales", "phase3_orders_fact", ids.root_group, policy_ids[0]),
            ("budget_region_code", "budget", "phase3_payments_fact", ids.other_group, policy_ids[1]),
            ("settlement_region", "settlement_amount", "phase3_settlement_fact", third_group, policy_ids[2]),
        ]
        for dimension, measure, table, group, rule_id in cases:
            request = routes.ExecuteRequest(model_id=str(ids.root_model), protocol="jdbc", force_route="source",
                raw_query=f'SELECT "{dimension}", SUM("{measure}") AS amount FROM phase3orders GROUP BY "{dimension}" ORDER BY "{dimension}"')
            answer = await _execute(factory, ids, principal=principal, request=request)
            async with factory() as source:
                oracle = list((await source.execute(text(f'SELECT "{dimension}", SUM(value) FROM "{schema}"."{table}" WHERE "{dimension}"=101 GROUP BY "{dimension}"'))).all())
                unrestricted_oracle = list((await source.execute(text(f'SELECT "{dimension}", SUM(value) FROM "{schema}"."{table}" GROUP BY "{dimension}" ORDER BY "{dimension}"'))).all())
            assert answer.rows == [{dimension: key, "amount": value} for key, value in oracle]
            assert answer.security_rules_applied == [str(rule_id)]
            receipt = await _read_runtime_parent_receipt(answer, ids)
            assert receipt.payload["security"]["rule_ids"] == [str(rule_id)]
            unrestricted = await _execute(factory, ids, principal=_ADMIN_PRINCIPAL, request=request)
            assert unrestricted.rows == [{dimension: key, "amount": value} for key, value in unrestricted_oracle]
            assert unrestricted.security_rules_applied == []
        composite = await _execute(factory, ids, principal=principal, request=_sales_budget_request(ids, region=101))
        async with factory() as source:
            independent = (await source.execute(text(
                f'SELECT a.period, a.region, a.amount, b.amount, a.amount-b.amount '
                f'FROM (SELECT sales_period_key AS period, sales_region_key AS region, SUM(value) AS amount FROM "{schema}".phase3_orders_fact WHERE sales_region_key=101 GROUP BY 1,2) a '
                f'JOIN (SELECT budget_period_key AS period, budget_region_code AS region, SUM(value) AS amount FROM "{schema}".phase3_payments_fact WHERE budget_region_code=101 GROUP BY 1,2) b USING (period, region)'
            ))).one()
        assert composite.rows == [dict(zip(("shared_period", "shared_region", "actual_sales", "budget", "variance"), independent))]
        receipt = await _read_runtime_parent_receipt(composite, ids)
        assert {tuple(child["payload"]["security"]["rule_ids"]) for child in receipt.payload["children"]} == {(str(policy_ids[0]),), (str(policy_ids[1]),)}
        aggregate_id = await _seed_sales_aggregate(factory, schema, ids)
        accelerated = await _execute(factory, ids, principal=principal,
                                     request=_sales_budget_request(ids, region=101).model_copy(update={"force_route": None}))
        assert accelerated.rows == composite.rows
        accelerated_receipt = await _read_runtime_parent_receipt(accelerated, ids)
        children = [child["payload"] for child in accelerated_receipt.payload["children"]]
        assert any(child["route"].get("aggregate_id") == str(aggregate_id) for child in children)
        assert {tuple(child["security"]["rule_ids"]) for child in children} == {(str(policy_ids[0]),), (str(policy_ids[1]),)}
        with pytest.raises(HTTPException) as exc:
            await _execute(factory, ids, principal=principal, request=routes.ExecuteRequest(
                model_id=str(ids.root_model), protocol="jdbc", force_route="source",
                raw_query='SELECT budget_region_code, SUM(actual_sales) FROM phase3orders GROUP BY budget_region_code'))
        assert exc.value.status_code == 422
        budget_request = routes.ExecuteRequest(
            model_id=str(ids.root_model), protocol="jdbc", force_route="source", client_kind="maintenance",
            raw_query='SELECT budget_region_code, SUM(budget) AS amount FROM phase3orders '
                      'GROUP BY budget_region_code ORDER BY budget_region_code',
        )
        async with factory() as db:
            budget_rule = await db.get(RowSecurityRule, policy_ids[1])
            budget_rule.applies_to_roles = ["budget_reader"]
            await db.commit()
        denied = await _execute(factory, ids, principal=principal, request=budget_request)
        assert denied.rows == [] and denied.security_rules_applied == ["__deny_all__"]
        assert denied._row_security_binding["compiled_predicate"] == "0 = 1"
        narrowed = await _execute(factory, ids, principal=principal, request=_sales_budget_request(ids, region=101))
        assert narrowed.rows == [{"shared_period": 2024, "shared_region": 101, "actual_sales": Decimal("12.00"), "budget": None, "variance": None}]
        narrow_receipt = await _read_runtime_parent_receipt(narrowed, ids)
        assert any(child["payload"]["security"]["rule_ids"] == ["__deny_all__"] for child in narrow_receipt.payload["children"])

        async with factory() as db:
            budget_rule = await db.get(RowSecurityRule, policy_ids[1])
            budget_rule.is_enabled = False
            await db.commit()
            budget_oracle = (await db.execute(text(
                f'SELECT budget_region_code, SUM(value) FROM "{schema}".phase3_payments_fact '
                'GROUP BY budget_region_code ORDER BY budget_region_code'
            ))).all()
        uncovered = await _execute(
            factory, ids, principal=principal,
            request=budget_request.model_copy(update={"client_kind": None}),
        )
        assert uncovered.rows == [
            {"budget_region_code": key, "amount": value} for key, value in budget_oracle
        ]
        assert uncovered.security_rules_applied == []
        probe = await _execute(factory, ids, principal=principal, request=budget_request)
        assert probe.cache_status == "cache_hit"
        assert probe.rows == uncovered.rows
        assert probe._row_security_binding == {"compiled_predicate": None, "applied_rules": []}
        restored = await _execute(factory, ids, principal=principal, request=_sales_budget_request(ids, region=101))
        assert restored.rows == composite.rows
        restored_receipt = await _read_runtime_parent_receipt(restored, ids)
        assert {tuple(child["payload"]["security"]["rule_ids"]) for child in restored_receipt.payload["children"]} == {
            (str(policy_ids[0]),), (),
        }


async def test_named_queries_bind_security_to_the_definition_fact_group():
    from shared.db.models import NamedQuery

    async with _isolated_catalog() as (factory, schema):
        ids = await _seed_same_model_sales_budget(factory, schema, enable_rls=True)
        budget_sql = (
            'SELECT budget_region_code, SUM(budget) AS amount FROM phase3orders '
            'GROUP BY budget_region_code ORDER BY budget_region_code'
        )
        sales_sql = 'SELECT sales_region_key, SUM(actual_sales) FROM phase3orders GROUP BY sales_region_key'
        async with factory() as db:
            rule = await db.get(RowSecurityRule, ids.root_rule)
            rule.applies_to_roles = ["reader"]
            rule.predicate_expression = "in('sales_region_key', '2147483648')"
            db.add_all([
                NamedQuery(model_id=ids.root_model, name="budget_rows", definition_sql=budget_sql, shape="aggregated"),
                NamedQuery(model_id=ids.root_model, name="sales_rows", definition_sql=sales_sql, shape="aggregated"),
            ])
            await db.flush()
            version = await db.get(ModelVersion, ids.root_version)
            version.snapshot_json = await snapshot_model(ids.root_model, db)
            await db.commit()
        invalidate(ids.root_model)
        principal = Principal(_USER, roles=frozenset({"reader"}))
        request = routes.ExecuteRequest(model_id=str(ids.root_model), raw_query=budget_sql, force_route="source")
        ordinary = await _execute(factory, ids, principal=principal, request=request)
        named = await _execute(
            factory, ids, principal=principal,
            request=request.model_copy(update={"raw_query": "SELECT * FROM @budget_rows"}),
        )
        assert ordinary.rows and named.rows == ordinary.rows
        assert named.security_rules_applied == []
        with pytest.raises(HTTPException) as refusal:
            await _execute(
                factory, ids, principal=principal,
                request=request.model_copy(update={"raw_query": "SELECT * FROM @sales_rows"}),
            )
        assert refusal.value.status_code == 422
        assert refusal.value.detail["error_type"] == "row_security_misconfigured"


async def test_group_row_policy_uses_private_backing_when_persona_and_cls_hide_its_field():
    """Bug-11150: policy backing does not expose a hidden persona namespace field."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed_same_model_sales_budget(factory, schema, enable_rls=True)
        persona_id = await _restrict_root_region_column(factory, ids)
        async with factory() as db:
            persona = await db.get(Persona, persona_id)
            persona.included_measure_ids = [str(ids.root_measure)]
            persona.included_dimension_ids = [str(ids.root_period_dimension)]
            await db.commit()
            current_user = CurrentUser("phase3-user", _TENANT, _USER, role="tenant_admin", roles=["tenant_admin"], raw_token="phase3-token")
            principal = _ADMIN_PRINCIPAL
            request = routes.ExecuteRequest(model_id=str(ids.root_model), protocol="jdbc", force_route="source",
                raw_query='SELECT SUM(actual_sales) AS amount FROM phase3orders', persona_id=str(persona_id))
            answer = await routes._handle_execute(request, db, user_identity=_USER, principal=principal,
                current_user=current_user, service_scope_verified=True, tenant_id=_TENANT,
                persona_id=str(persona_id), persona=persona)
            oracle = await db.scalar(text(f'SELECT SUM(value) FROM "{schema}".phase3_orders_fact WHERE sales_region_key=101'))
            assert answer.rows == [{"amount": oracle}] and oracle == Decimal("12.00")
            assert answer.security_rules_applied == [str(ids.root_rule)]
            with pytest.raises(HTTPException) as denied:
                await routes._handle_execute(request.model_copy(update={"raw_query": 'SELECT sales_region_key, SUM(actual_sales) AS amount FROM phase3orders GROUP BY sales_region_key'}),
                    db, user_identity=_USER, principal=principal, current_user=current_user,
                    service_scope_verified=True, tenant_id=_TENANT, persona_id=str(persona_id), persona=persona)
            assert denied.value.status_code == 403


@pytest.mark.parametrize("filter_only", [False, True])
async def test_same_model_sales_budget_restricted_persona_composes_known_answer(
    monkeypatch,
    filter_only,
):
    captured_queries: list[str] = []
    execute_routed_query = routes.execute_routed_query

    async def capture_child_query(bound, decision, db):
        captured_queries.append(decision.rewritten_query)
        return await execute_routed_query(bound, decision, db)

    monkeypatch.setattr(qr_routed_execution, "execute_routed_query", capture_child_query)
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed_same_model_sales_budget(factory, schema)
        persona_id = await _create_same_model_restricted_persona(factory, ids)
        response = await _execute(
            factory,
            ids,
            principal=Principal(user_identity=_USER, roles=frozenset({"member"})),
            role="member",
            request=(_sales_budget_period_request(ids, region=101, persona_id=str(persona_id))
                     if filter_only else _sales_budget_request(ids, persona_id=str(persona_id))),
        )

        assert response.rows == [{
            "shared_period": 2024,
            **({} if filter_only else {"shared_region": 101}),
            "actual_sales": Decimal("12.00"),
            "budget": Decimal("5.00"),
            "variance": Decimal("7.00"),
        }]
        assert response.route_type == "composite"
        assert len(captured_queries) == 2
        order_queries = [
            query for query in captured_queries if "phase3_orders_fact" in query
        ]
        budget_queries = [
            query for query in captured_queries if "phase3_payments_fact" in query
        ]
        assert len(order_queries) == len(budget_queries) == 1
        assert "phase3_payments_fact" not in order_queries[0]
        assert "phase3_orders_fact" not in budget_queries[0]

        receipt = await _read_runtime_parent_receipt(response, ids)
        assert receipt.persona_id == persona_id


async def test_row_aligned_composite_applies_caller_limit_only_after_child_queries(
    monkeypatch,
):
    captured_queries: list[str] = []
    execute_routed_query = routes.execute_routed_query

    async def capture_child_query(bound, decision, db):
        captured_queries.append(decision.rewritten_query)
        return await execute_routed_query(bound, decision, db)

    monkeypatch.setattr(qr_routed_execution, "execute_routed_query", capture_child_query)
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(
            factory,
            schema,
            operator="add",
            output_shape="row_aligned",
        )
        response = await _execute(
            factory,
            ids,
            principal=None,
            request=_request(ids, row_limit=2),
        )

        assert response.route_type == "composite"
        assert response.columns == ["shared_region", "combined_value"]
        assert len(response.rows) == 2
        assert response.rows_returned == 2
        assert response.truncated is True
        assert response.row_limit == 2
        expected_rows = {
            (101, Decimal("15.00")),
            (202, Decimal("107.00")),
            (303, None),
        }
        limited_rows = {
            (row["shared_region"], row["combined_value"])
            for row in response.rows
        }
        # Row order is not declared by this program, so the limit may select
        # either valid first two rows.  The unbounded test above proves the
        # complete deterministic row set; this guard proves only final limiting.
        assert limited_rows <= expected_rows
        assert len(limited_rows) == 2
        assert len(captured_queries) == 2
        assert all("LIMIT" not in query.upper() for query in captured_queries)
        assert all("GROUP BY" in query.upper() for query in captured_queries)
        assert all(" JOIN " not in query.upper() for query in captured_queries)

        receipt = await _read_runtime_parent_receipt(response, ids)
        payload = receipt.payload
        assert payload["request"]["limit"] is None
        assert payload["observation"]["rows_returned"] == 2
        assert [
            child["payload"]["observation"]["rows_returned"]
            for child in payload["children"]
        ] == [2, 3]
        assert [
            child["payload"]["request"]["limit"]
            for child in payload["children"]
        ] == [None, None]
        generations = await _published_runtime_generations(ids)
        assert len(generations) == 2
        assert {generation.receipt_id for generation in generations} == {
            uuid.UUID(response.receipt_id)
        }


@pytest.mark.parametrize(
    ("limit", "offset", "expected_count"),
    [(1, 1, 1)],
)
async def test_row_aligned_composite_applies_parent_window_after_children(
    monkeypatch,
    limit,
    offset,
    expected_count,
):
    captured_queries: list[str] = []
    execute_routed_query = routes.execute_routed_query

    async def capture_child_query(bound, decision, db):
        captured_queries.append(decision.rewritten_query)
        return await execute_routed_query(bound, decision, db)

    monkeypatch.setattr(qr_routed_execution, "execute_routed_query", capture_child_query)
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", output_shape="row_aligned")
        response = await _execute(
            factory,
            ids,
            principal=None,
            request=_request(ids, limit=limit, offset=offset),
        )

        assert response.route_type == "composite"
        assert response.columns == ["shared_region", "combined_value"]
        assert len(response.rows) == expected_count
        assert response.rows_returned == expected_count
        assert response.truncated is False
        assert response.row_limit is None
        assert len(captured_queries) == 2
        assert all("LIMIT" not in query.upper() for query in captured_queries)
        assert all("GROUP BY" in query.upper() for query in captured_queries)
        receipt = await _read_runtime_parent_receipt(response, ids)
        assert receipt.payload["request"]["limit"] == limit
        assert receipt.payload["request"]["offset"] == offset
        assert receipt.payload["observation"]["rows_returned"] == expected_count


async def test_row_aligned_parent_window_binds_hard_cap_after_sql_window(monkeypatch):
    monkeypatch.setattr(
        "src.composition.row_aligned_runtime.system_snapshot_get",
        lambda _key: 2,
    )
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", output_shape="row_aligned")
        response = await _execute(
            factory,
            ids,
            principal=None,
            request=_request(ids, limit=2),
        )

        # The unwindowed composition has three keys, but the requested SQL
        # window leaves two rows.  The hard cap must inspect that final window.
        assert response.route_type == "composite"
        assert response.rows_returned == 2
        assert len(response.rows) == 2
        assert response.truncated is False
        receipt = await _read_runtime_parent_receipt(response, ids)
        assert receipt.payload["observation"]["rows_returned"] == 2


_REAL_CLEANUP_ROLE = pytest.mark.skipif(
    not _CLEANUP_RUNTIME_URL,
    reason=(
        "set TESSALLITE_CLEANUP_RUNTIME_DB_URL to the disposable runtime "
        "cleanup-role DSN"
    ),
)


async def _runtime_generation_for_lifecycle_test(app_factory):
    await _retire_generations()
    reservation = await reserve_workarea_generation(
        tenant_id=_TENANT,
        project_id=uuid.uuid4(),
        model_id=uuid.uuid4(),
        limits=workarea_limits(),
        session_factory=app_factory,
    )
    await build_operand_relation(
        reservation,
        [WorkareaColumn("value", "numeric")],
        [{"value": Decimal("1.00")}],
        session_factory=app_factory,
    )
    return reservation


async def test_concurrent_reservations_respect_one_build_slot_and_report_overdue_work(monkeypatch):
    from shared.config.settings import get_settings
    from src.api import workarea_status

    await _retire_generations()
    engine = create_async_engine(_RUNTIME_URL)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    limits = replace(workarea_limits(), max_concurrent_builds=1)
    scope = dict(tenant_id=_TENANT, project_id=uuid.uuid4(), model_id=uuid.uuid4())

    async def runtime_factory(_explicit):
        return factory

    monkeypatch.setattr(workarea_status, "session_factory_or_default", runtime_factory)
    admin = CurrentUser(_USER, "__system__", _USER, role="system_admin")
    try:
        attempts = await asyncio.gather(*(
            reserve_workarea_generation(**scope, limits=limits, session_factory=factory)
            for _ in range(4)
        ), return_exceptions=True)
        winners = [attempt for attempt in attempts if not isinstance(attempt, BaseException)]
        assert len(winners) == 1
        assert sum(isinstance(attempt, WorkareaCapacityExceeded) for attempt in attempts) == 3
        winner, = winners
        async with factory.begin() as session:
            generation = await session.get(WorkareaGeneration, winner.generation_id)
            generation.created_at -= timedelta(seconds=limits.orphan_safety_seconds + 10)
            generation.orphan_purge_after = generation.created_at + timedelta(
                seconds=limits.orphan_safety_seconds,
            )

        status = await workarea_status.runtime_workarea_status(admin)
        assert status.active_builds == status.reserved_entries == status.stuck_builds == 1
        assert status.reserved_bytes == winner.reserved_bytes
        building = status.states[WorkareaGenerationState.BUILDING]
        assert building.count == 1
        assert building.oldest_age_seconds >= limits.orphan_safety_seconds
        assert status.states[WorkareaGenerationState.PUBLISHED].oldest_age_seconds is None
        assert status.published_reuse_enabled is True
        assert status.reuse_window_seconds == limits.admit_seconds

        # A combined report waits for the build place and gets it when it is free.
        waiting = asyncio.create_task(wait_for_workarea(
            lambda: reserve_workarea_generation(**scope, limits=limits, session_factory=factory)
        ))
        await asyncio.sleep(0.5)
        assert not waiting.done()
        await retire_workarea_generation(winner.generation_id, session_factory=factory)
        next_build = await waiting
        assert next_build.generation_id != winner.generation_id
        monkeypatch.setattr(get_settings(), "RUNTIME_WORKAREA_BUSY_WAIT_SECONDS", 0)
        with pytest.raises(WorkareaBusy):
            await wait_for_workarea(
                lambda: reserve_workarea_generation(**scope, limits=limits, session_factory=factory)
            )
    finally:
        await _retire_generations()
        await engine.dispose()


@_REAL_CLEANUP_ROLE
async def test_pressure_sweep_claim_prevents_reuse_after_the_physical_probe(monkeypatch):
    from shared import workarea_physical_selection
    from shared.db import runtime_workarea_lifecycle as lifecycle

    await _retire_generations()
    app_engine = create_async_engine(_RUNTIME_URL)
    cleanup_engine = create_async_engine(_CLEANUP_RUNTIME_URL)
    app_factory = async_sessionmaker(app_engine, expire_on_commit=False)
    cleanup_factory = async_sessionmaker(cleanup_engine, expire_on_commit=False)
    limits = replace(workarea_limits(), max_live_entries=1)
    scope = dict(tenant_id=_TENANT, project_id=uuid.uuid4(), model_id=uuid.uuid4())
    key = "secured-operand"
    columns = [WorkareaColumn("value", "numeric")]
    probe = workarea_physical_selection.select_workarea_relation
    drop = lifecycle.drop_runtime_relation
    claimed, admit_finished = asyncio.Event(), asyncio.Event()
    sweep = None

    async def wait_to_drop(*args, **kwargs):
        claimed.set()
        await admit_finished.wait()
        return await drop(*args, **kwargs)

    async def probe_during_sweep(*args, **kwargs):
        nonlocal sweep
        verdict = await probe(*args, **kwargs)
        assert verdict.ok
        sweep = asyncio.create_task(cleanup_due_workarea_generations(
            session_factory=cleanup_factory, limits=limits,
        ))
        await asyncio.wait_for(claimed.wait(), timeout=5)
        return verdict

    try:
        reservation = await reserve_workarea_generation(
            **scope, semantic_fingerprint=key, session_factory=app_factory, limits=limits,
        )
        usage = await build_operand_relation(
            reservation, columns, [{"value": Decimal("1")}], session_factory=app_factory,
        )
        (generation,), _ = await finalize_workarea_generations(
            {reservation.generation_id: usage}, None, session_factory=app_factory, limits=limits,
        )
        lookup = dict(**scope, semantic_fingerprint=key, expected_columns=columns, session_factory=app_factory)
        assert await lookup_reusable_workarea_generation(**lookup, limits=limits) is not None
        shorter = replace(limits, admit_seconds=1)
        assert await lookup_reusable_workarea_generation(
            **lookup, limits=shorter, now=generation.finalized_at + timedelta(seconds=1),
        ) is None
        async with app_factory.begin() as session:
            current = await session.get(WorkareaGeneration, reservation.generation_id)
            assert current.last_used_at > generation.finalized_at
            current.last_used_at -= timedelta(seconds=limits.completion_margin_seconds + 1)

        monkeypatch.setattr(lifecycle, "drop_runtime_relation", wait_to_drop)
        monkeypatch.setattr(workarea_physical_selection, "select_workarea_relation", probe_during_sweep)
        try:
            hit = await asyncio.wait_for(
                lookup_reusable_workarea_generation(**lookup, limits=limits), timeout=10,
            )
            assert hit is None
        finally:
            admit_finished.set()
            if sweep is not None:
                assert (await asyncio.wait_for(sweep, timeout=10)).retired == 1

        retired = await read_workarea_generation(reservation.generation_id, session_factory=app_factory)
        assert retired.state == WorkareaGenerationState.RETIRED.value
    finally:
        await _retire_generations()
        await app_engine.dispose()
        await cleanup_engine.dispose()


@_REAL_CLEANUP_ROLE
async def test_cleanup_role_refuses_active_relation_then_reclaims_evicting_one():
    app_engine = create_async_engine(_RUNTIME_URL, future=True)
    cleanup_engine = create_async_engine(_CLEANUP_RUNTIME_URL, future=True)
    app_factory = async_sessionmaker(app_engine, expire_on_commit=False)
    cleanup_factory = async_sessionmaker(cleanup_engine, expire_on_commit=False)
    reservation = await _runtime_generation_for_lifecycle_test(app_factory)
    try:
        from shared.db.runtime_workarea_relations import drop_relation

        receipt_insert = text(
            "INSERT INTO receipts.execution_receipts "
            "(receipt_id, tenant_id, project_id, model_id, user_identity, "
            "protocol, canonical_hash, payload, created_at) "
            "VALUES ('00000000-0000-4000-8000-000000000001', 'blocked', "
            "'00000000-0000-4000-8000-000000000002', "
            "'00000000-0000-4000-8000-000000000003', 'blocked', 'test', "
            "'blocked', '{}'::jsonb, now())"
        )
        receipt_update = text(
            "UPDATE receipts.execution_receipts SET payload = '{}'::jsonb "
            "WHERE false"
        )
        receipt_delete = text(
            "DELETE FROM receipts.execution_receipts WHERE false"
        )
        # Runtime migration 0248 grants DELETE only to the cleanup role for
        # retention. It still cannot fabricate or alter receipt evidence.
        for statement in (receipt_insert, receipt_update):
            async with cleanup_factory() as runtime_db:
                with pytest.raises(ProgrammingError, match="permission denied"):
                    await runtime_db.execute(statement)
        async with cleanup_factory() as runtime_db:
            await runtime_db.execute(receipt_delete)
            await runtime_db.rollback()

        with pytest.raises(WorkareaStateError):
            await drop_relation(
                reservation.relation_name,
                session_factory=cleanup_factory,
                require_eligible=True,
            )

        async with app_factory() as runtime_db:
            async with runtime_db.begin():
                generation = await runtime_db.get(
                    WorkareaGeneration,
                    reservation.generation_id,
                    with_for_update=True,
                )
                assert generation is not None
                generation.state = "EVICTING"
                generation.cleanup_claimed_at = None
                generation.cleanup_retry_after = None
                await runtime_db.flush()

        summary = await cleanup_due_workarea_generations(
            limits=workarea_limits(),
            session_factory=cleanup_factory,
        )
        assert summary.claimed == 1
        assert summary.retired == 1
        assert summary.failed == 0
        async with app_factory() as runtime_db:
            generation = await runtime_db.get(
                WorkareaGeneration,
                reservation.generation_id,
            )
            assert generation is not None
            assert generation.state == "RETIRED"
    finally:
        await app_engine.dispose()
        await cleanup_engine.dispose()


@_REAL_CLEANUP_ROLE
async def test_cleanup_waits_for_normal_reader_and_reclaims_restart_invalid_relation():
    app_engine = create_async_engine(_RUNTIME_URL, future=True)
    cleanup_engine = create_async_engine(_CLEANUP_RUNTIME_URL, future=True)
    reader_engine = create_async_engine(_RUNTIME_URL, future=True)
    app_factory = async_sessionmaker(app_engine, expire_on_commit=False)
    cleanup_factory = async_sessionmaker(cleanup_engine, expire_on_commit=False)
    reservation = await _runtime_generation_for_lifecycle_test(app_factory)
    try:
        old_start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        async with app_factory() as runtime_db:
            async with runtime_db.begin():
                generation = await runtime_db.get(
                    WorkareaGeneration,
                    reservation.generation_id,
                    with_for_update=True,
                )
                assert generation is not None
                generation.database_started_at = old_start
                generation.orphan_purge_after = datetime(
                    2099, 1, 1, tzinfo=timezone.utc
                )
                await runtime_db.flush()

        async with reader_engine.connect() as reader:
            transaction = await reader.begin()
            value, relation_oid = (await reader.execute(
                text(f"SELECT value, tableoid FROM {quoted_relation(reservation.relation_name)}")
            )).one()
            assert value == Decimal("1.00")
            cleanup_task = asyncio.create_task(
                cleanup_due_workarea_generations(
                    limits=workarea_limits(),
                    session_factory=cleanup_factory,
                )
            )
            try:
                # A second sweep must not win the claim while the first is
                # still connecting. Observe the DROP waiting on this reader.
                blocked_drop = text("""
                    SELECT EXISTS (
                        SELECT FROM pg_locks
                        WHERE relation = :oid AND NOT granted
                          AND mode = 'AccessExclusiveLock'
                          AND pg_backend_pid() = ANY(pg_blocking_pids(pid))
                    )
                """)
                async with asyncio.timeout(5):
                    while not await reader.scalar(blocked_drop, {"oid": relation_oid}):
                        assert not cleanup_task.done(), cleanup_task.result()
                        await asyncio.sleep(0.01)
                assert not cleanup_task.done()
                second_summary = await asyncio.wait_for(
                    cleanup_due_workarea_generations(
                        limits=workarea_limits(),
                        session_factory=cleanup_factory,
                    ),
                    timeout=5,
                )
                assert second_summary.claimed == 0
                assert second_summary.retired == 0
            finally:
                await transaction.commit()
                summary = await asyncio.wait_for(cleanup_task, timeout=5)

        assert summary.claimed == 1
        assert summary.retired == 1
        assert summary.failed == 0
    finally:
        await app_engine.dispose()
        await cleanup_engine.dispose()
        await reader_engine.dispose()


@_REAL_CLEANUP_ROLE
async def test_closed_composite_tables_release_capacity_after_the_reader_margin(
    monkeypatch,
):
    from shared.db import runtime_workarea_lifecycle as lifecycle
    from src.composition import row_aligned_runtime

    small_limits = replace(workarea_limits(), max_live_entries=2)
    monkeypatch.setattr(
        row_aligned_runtime,
        "workarea_limits",
        lambda: small_limits,
    )
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add")
        app_engine = create_async_engine(_RUNTIME_URL, future=True)
        cleanup_engine = create_async_engine(_CLEANUP_RUNTIME_URL, future=True)
        app_factory = async_sessionmaker(app_engine, expire_on_commit=False)
        cleanup_factory = async_sessionmaker(cleanup_engine, expire_on_commit=False)
        try:
            for cycle in range(2):
                routes._cache.clear()
                response = await _execute(
                    factory,
                    ids,
                    principal=None,
                    request=_request(ids, row_limit=cycle + 1),
                )
                receipt_id = uuid.UUID(response.receipt_id)
                generations = await _published_runtime_generations(ids)
                assert len(generations) == 2

                closed_at = datetime.now(timezone.utc)
                for model_id in {generation.model_id for generation in generations}:
                    await close_workarea_admission_for_model(
                        model_id, session_factory=app_factory, closed_at=closed_at, limits=small_limits,
                    )
                closed = await _published_runtime_generations(ids)
                assert len(closed) == 2
                original_deadlines = {row.generation_id: row.purge_after for row in generations}
                assert all(generation.admit_until == closed_at for generation in closed)
                assert all(row.purge_after < original_deadlines[row.generation_id] for row in closed)
                early = await cleanup_due_workarea_generations(
                    limits=small_limits, session_factory=cleanup_factory,
                )
                assert early.claimed == 0

                last_purge = max(generation.purge_after for generation in closed)
                with monkeypatch.context() as clock:
                    clock.setattr(lifecycle, "now_utc", lambda: last_purge)
                    summary = await cleanup_due_workarea_generations(
                        limits=small_limits, session_factory=cleanup_factory,
                    )
                assert summary.claimed == 2
                assert summary.retired == 2

                receipt = await read_execution_receipt(
                    receipt_id,
                    tenant_id=_TENANT,
                    project_id=ids.project,
                    model_id=ids.root_model,
                    session_factory=app_factory,
                )
                assert receipt is not None
                async with app_factory() as runtime_db:
                    capacity = await runtime_db.execute(
                        text(
                            "SELECT reserved_entries, reserved_bytes "
                            "FROM workarea.capacity WHERE capacity_id = 1"
                        )
                    )
                    entries, bytes_reserved = capacity.one()
                    assert entries == 0
                    assert bytes_reserved == 0
        finally:
            await app_engine.dispose()
            await cleanup_engine.dispose()


@pytest.mark.parametrize("output_shape", ["row_aligned", "scalar"])
async def test_disposable_composite_tables_release_capacity_before_the_next_answer(
    monkeypatch, output_shape,
):
    from shared.config.settings import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings, "RUNTIME_WORKAREA_PUBLISHED_REUSE_ENABLED", False)
    monkeypatch.setattr(settings, "RUNTIME_WORKAREA_MAX_LIVE_ENTRIES", 2)
    engine = create_async_engine(_RUNTIME_URL)
    runtime_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with _isolated_catalog() as (factory, schema):
            ids = await _seed(
                factory, schema, operator="add", output_shape=output_shape, root_compatibility="rollup",
            )
            for row_limit in (1, 2):
                response = await _execute(
                    factory, ids, principal=None, request=_request(ids, row_limit=row_limit),
                )
                assert response.route_type == "composite"
                assert await _read_runtime_parent_receipt(response, ids)
                async with runtime_factory() as runtime_db:
                    capacity = await runtime_db.get(WorkareaCapacity, CAPACITY_ID)
                    assert capacity.reserved_entries == capacity.reserved_bytes == capacity.active_builds == 0
    finally:
        await engine.dispose()



async def test_kpi_client_kind_matches_ordinary_separate_group_composition():
    """KPI multi-measure SQL across separate FactGroups matches ordinary compose."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed_same_model_sales_budget(factory, schema)
        await _clear_published_semantic_programs(factory, ids)
        raw = (
            'SELECT "shared_period", "shared_region", '
            'SUM("actual_sales") AS "actual_sales", '
            'SUM("budget") AS "budget" '
            'FROM "phase3orders" '
            'WHERE "shared_region" = 101 '
            'GROUP BY "shared_period", "shared_region" '
            'ORDER BY "shared_period", "shared_region"'
        )
        ordinary = await _execute(
            factory,
            ids,
            principal=Principal(
                user_identity=_USER, roles=frozenset({"tenant_admin"})
            ),
            request=routes.ExecuteRequest(
                model_id=str(ids.root_model),
                protocol="jdbc",
                force_route="source",
                raw_query=raw,
            ),
        )
        kpi = await _execute(
            factory,
            ids,
            principal=Principal(
                user_identity=_USER, roles=frozenset({"tenant_admin"})
            ),
            request=routes.ExecuteRequest(
                model_id=str(ids.root_model),
                protocol="jdbc",
                force_route="source",
                client_kind="kpi",
                raw_query=raw,
            ),
        )
        expected = [{
            "shared_period": 2024,
            "shared_region": 101,
            "actual_sales": Decimal("12.00"),
            "budget": Decimal("5.00"),
        }]
        assert ordinary.route_type == "composite"
        assert ordinary.rows == expected
        assert kpi.rows == ordinary.rows
        assert kpi.columns == ordinary.columns
        assert kpi.route_type == ordinary.route_type
        assert kpi.security_rules_applied == ordinary.security_rules_applied


async def test_linked_fact_single_measure_uses_full_group_population_inner():
    """Linked FactGroup population-defining joins apply even for one measure.

    KPI may fetch ``SUM("value")`` alone (on-miss path) or batch with Budget.
    Either way the governed group graph — including INNER budget participation —
    filters Sales to the joint population (EMEA 100, not EMEA+APAC 150). Multi-
    measure batch still remains the preferred path so one /execute decides the
    full measure set together (separate-group composition, receipt identity).
    """
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(
            factory,
            schema,
            operator="add",
            root_rows=[
                {"r": "EMEA", "v": Decimal("100.00")},
                {"r": "APAC", "v": Decimal("50.00")},
            ],
            other_rows=[{"r": "EMEA", "v": Decimal("60.00")}],
        )
        await _publish_linked_fact_group(
            factory, schema, ids, topology="two", join_type="inner",
        )
        multi = await _execute(
            factory,
            ids,
            principal=None,
            request=routes.ExecuteRequest(
                model_id=str(ids.root_model),
                protocol="jdbc",
                force_route="source",
                client_kind="kpi",
                raw_query=(
                    'SELECT SUM("value") AS "sales", SUM("budget_value") AS "budget" '
                    'FROM "phase3orders"'
                ),
            ),
        )
        sales_only = await _execute(
            factory,
            ids,
            principal=None,
            request=routes.ExecuteRequest(
                model_id=str(ids.root_model),
                protocol="jdbc",
                force_route="source",
                client_kind="kpi",
                raw_query='SELECT SUM("value") AS "sales" FROM "phase3orders"',
            ),
        )
        # Joint INNER population — APAC sales without budget is excluded.
        assert multi.rows == [{"sales": Decimal("100.00"), "budget": Decimal("60.00")}]
        assert sales_only.rows == [{"sales": Decimal("100.00")}]


# --- Lane 5: working-table reuse (built after security, keyed by the secured query) ---


def _reuse_request(ids: SimpleNamespace, *, force_route: str | None = None) -> routes.ExecuteRequest:
    """The ordinary request (no route pin) so a published working table may be reused."""
    return routes.ExecuteRequest(**{**_request(ids).model_dump(), "force_route": force_route})


def _sorted_rows(response) -> list[dict]:
    return sorted(response.rows, key=lambda row: str(row.get("shared_region")))


@pytest.mark.parametrize("output_shape", ["row_aligned", "scalar"])
async def test_warm_operands_preserve_composite_results_and_paging(output_shape):
    """Cold, warm and paged composition preserve values and independent receipts."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", output_shape=output_shape,
                          root_compatibility="rollup")
        first = await _execute(factory, ids, principal=None, request=_reuse_request(ids))
        published = await _published_runtime_generations(ids)
        operands = {g.generation_id for g in published}
        assert len(operands) == 2
        oldest_at = published[0].finalized_at - timedelta(minutes=2)
        engine = create_async_engine(_RUNTIME_URL)
        try:
            runtime_factory = async_sessionmaker(engine, expire_on_commit=False)
            async with runtime_factory.begin() as runtime_db:
                oldest = await runtime_db.get(WorkareaGeneration, published[0].generation_id)
                oldest.finalized_at = oldest_at
        finally:
            await engine.dispose()

        second = await _execute(factory, ids, principal=None, request=_reuse_request(ids))
        paged_request = routes.ExecuteRequest(**{
            **_request(ids, limit=1, offset=1).model_dump(), "force_route": None,
        })
        paged = await _execute(factory, ids, principal=None, request=paged_request)
        after_operands = {g.generation_id for g in await _published_runtime_generations(ids)}

        assert _sorted_rows(second) == _sorted_rows(first)
        assert second.freshness is not None and not second.freshness.is_live
        assert second.freshness.last_refreshed_at is None
        assert second.freshness.oldest_working_table_published_at == oldest_at
        assert len({first.receipt_id, second.receipt_id, paged.receipt_id}) == 3
        if output_shape in {"scalar", "measure"}:
            assert first.rows == [{"combined_value": Decimal("122.00")}]
        assert after_operands == operands  # nothing rebuilt
        if output_shape == "row_aligned":
            assert len(paged.rows) == 1 and paged.rows[0] in first.rows
        else:
            assert paged.rows == [] and paged.columns == ["combined_value"]


@pytest.mark.parametrize("output_shape", ["row_aligned", "scalar"])
async def test_warm_operands_keep_the_aggregate_refresh_time_and_warning(output_shape, monkeypatch):
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", output_shape=output_shape)
        grain = "sales_region_key" if output_shape == "row_aligned" else "region"
        aggregate_id = await _seed_sales_aggregate(
            factory, schema, ids, grain=(grain,), measure_name="value",
        )
        failed_at = datetime.now(timezone.utc) - timedelta(minutes=10)
        refreshed_at = failed_at - timedelta(hours=1)
        async with factory.begin() as db:
            aggregate = await db.get(AggregateDefinition, aggregate_id)
            aggregate.last_refreshed_at = refreshed_at
            db.add(AggregateRefreshRun(
                aggregate_definition_id=aggregate_id, refresh_mode="full",
                status="failed", started_at=failed_at, completed_at=failed_at,
            ))
        invalidate_aggregate_inventory(ids.root_model)

        execute_child = AsyncMock(wraps=qr_query_observation.execute_deferred_observation)
        monkeypatch.setattr(qr_query_observation, "execute_deferred_observation", execute_child)
        cold = await _execute(factory, ids, principal=None, request=_reuse_request(ids))
        assert execute_child.await_count == 2
        assert cold.freshness.last_refreshed_at == refreshed_at
        assert cold.freshness.latest_refresh_failed is True
        assert cold.freshness.oldest_working_table_published_at is None
        published = await _published_runtime_generations(ids)
        assert len(published) == 2
        oldest_publication = min(generation.finalized_at for generation in published)
        assert refreshed_at < failed_at < oldest_publication

        warm = await _execute(factory, ids, principal=None, request=_reuse_request(ids))
        assert execute_child.await_count == 2
        assert _sorted_rows(warm) == _sorted_rows(cold)
        assert warm.freshness.last_refreshed_at == refreshed_at
        assert warm.freshness.latest_refresh_failed is True
        assert warm.freshness.is_stale == cold.freshness.is_stale
        assert warm.freshness.oldest_working_table_published_at == oldest_publication


@pytest.mark.parametrize("output_shape", ["row_aligned"])
async def test_concurrent_readers_share_operands_with_independent_receipts(output_shape):
    """H-064: simultaneous warm readers share data, never receipt identity."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", output_shape=output_shape,
                          root_compatibility="rollup")
        first = await _execute(factory, ids, principal=None, request=_reuse_request(ids))
        operands = {g.generation_id for g in await _published_runtime_generations(ids)}
        assert len(operands) == 2
        ready, release = asyncio.Event(), asyncio.Event()
        waiting = 0

        async def reader():
            nonlocal waiting
            waiting += 1
            if waiting == 2:
                ready.set()
            await release.wait()
            return await _execute(factory, ids, principal=None, request=_reuse_request(ids))

        readers = [asyncio.create_task(reader()) for _ in range(2)]
        try:
            await ready.wait()
            release.set()
            concurrent = await asyncio.gather(*readers)
        finally:
            release.set()
            for task in readers:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*readers, return_exceptions=True)
        expected = ([{"shared_region": 101, "combined_value": Decimal("15.00")},
                     {"shared_region": 202, "combined_value": Decimal("107.00")},
                     {"shared_region": 303, "combined_value": None}]
                    if output_shape == "row_aligned"
                    else [{"combined_value": Decimal("122.00")}])
        assert _sorted_rows(first) == expected
        for response in concurrent:
            assert _sorted_rows(response) == expected and response.columns == first.columns
            assert response.route_type == "composite" and response.truncated is False
            receipt = await _read_runtime_parent_receipt(response, ids)
            assert receipt.payload["scope"]["model_id"] == str(ids.root_model)
            observed = receipt.payload["observation"]["generations"]
            assert {uuid.UUID(g["generation_id"]) for g in observed} == operands
            assert all(child["payload"]["observation"]["source"] is None
                       for child in receipt.payload["children"])
        assert len({first.receipt_id, *(response.receipt_id for response in concurrent)}) == 3
        assert {g.generation_id for g in await _published_runtime_generations(ids)} == operands


@pytest.mark.parametrize("output_shape", ["row_aligned", "scalar"])
async def test_concurrent_rebuild_never_reuses_unpublished_inputs(monkeypatch, output_shape):
    """H-064 / Bug-11082: real BUILDING results are private until publication."""
    from shared.config.settings import get_settings

    # Two actual rebuilds each reserve two inputs, while
    # the baseline's published results remain. Configure that finite test budget
    # through the existing settings; all production admission checks still run.
    settings = get_settings()
    monkeypatch.setattr(settings, "RUNTIME_WORKAREA_MAX_CONCURRENT_BUILDS", 4)
    monkeypatch.setattr(settings, "RUNTIME_WORKAREA_MAX_BYTES",
                        3 * settings.RUNTIME_WORKAREA_REQUEST_MAX_BYTES)
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", output_shape=output_shape,
                          root_compatibility="rollup")
        baseline = await _execute(factory, ids, principal=None, request=_reuse_request(ids))
        old_operands = await _published_runtime_generations(ids)
        old_ids = {g.generation_id for g in old_operands}
        assert len(old_ids) == 2
        engine = create_async_engine(_RUNTIME_URL, future=True)
        runtime_factory = async_sessionmaker(engine, expire_on_commit=False)
        rebuilding = reached = None
        staged, release = asyncio.Event(), asyncio.Event()
        finalizer = routes.finalize_workarea_generations

        async def hold_first_publication(*args, **kwargs):
            if not staged.is_set():
                staged.set()
                await release.wait()
            return await finalizer(*args, **kwargs)

        async def unfinished_generations():
            async with runtime_factory() as db:
                return list((await db.execute(select(WorkareaGeneration).where(
                    WorkareaGeneration.tenant_id == _TENANT,
                    WorkareaGeneration.project_id == ids.project,
                    WorkareaGeneration.state == "BUILDING",
                ))).scalars().all())

        try:
            await retire_workarea_generation(old_operands[0].generation_id,
                                            session_factory=runtime_factory)
            monkeypatch.setattr('shared.db.runtime_workarea.finalize_workarea_generations', hold_first_publication)
            rebuilding = asyncio.create_task(_execute(
                factory, ids, principal=None, request=_reuse_request(ids)))
            reached = asyncio.create_task(staged.wait())
            await asyncio.wait((rebuilding, reached), return_when=asyncio.FIRST_COMPLETED)
            if rebuilding.done():
                await rebuilding  # Surface a real failure instead of waiting for a missing event.
                pytest.fail("rebuilding request did not reach the publication boundary")
            unfinished = await unfinished_generations()
            unfinished_ids = {g.generation_id for g in unfinished}
            unfinished_operands = {g.generation_id for g in unfinished if g.relation_kind == "operand"}
            assert len(unfinished) == 2 and len(unfinished_operands) == 2
            assert all(g.receipt_id is None and g.finalized_at is None for g in unfinished)
            assert {(g.model_id, g.semantic_fingerprint, g.schema_fingerprint)
                    for g in unfinished if g.relation_kind == "operand"} == {
                        (g.model_id, g.semantic_fingerprint, g.schema_fingerprint) for g in old_operands}

            concurrent = await _execute(factory, ids, principal=None, request=_reuse_request(ids))
            assert {g.generation_id for g in await unfinished_generations()} == unfinished_ids
            concurrent_receipt = await _read_runtime_parent_receipt(concurrent, ids)
            concurrent_ids = {uuid.UUID(g["generation_id"])
                              for g in concurrent_receipt.payload["observation"]["generations"]}
            assert len(concurrent_ids) == 2 and concurrent_ids.isdisjoint(old_ids | unfinished_ids)
            release.set()
            completed = await rebuilding
            expected = ([{"shared_region": 101, "combined_value": Decimal("15.00")},
                         {"shared_region": 202, "combined_value": Decimal("107.00")},
                         {"shared_region": 303, "combined_value": None}]
                        if output_shape == "row_aligned"
                        else [{"combined_value": Decimal("122.00")}])
            assert _sorted_rows(baseline) == expected
            for response in (concurrent, completed):
                assert _sorted_rows(response) == expected and response.columns == baseline.columns
                assert response.rows_returned == len(expected) and response.truncated is False
                receipt = await _read_runtime_parent_receipt(response, ids)
                assert all(child["payload"]["observation"]["source"] is not None
                           for child in receipt.payload["children"])
            completed_receipt = await _read_runtime_parent_receipt(completed, ids)
            assert {uuid.UUID(g["generation_id"])
                    for g in completed_receipt.payload["observation"]["generations"]} == unfinished_operands
            assert len({baseline.receipt_id, concurrent.receipt_id, completed.receipt_id}) == 3
            assert await unfinished_generations() == []
            published = {g.generation_id for g in await _published_runtime_generations(ids)}
            assert published == (old_ids - {old_operands[0].generation_id}) | unfinished_operands | concurrent_ids
        finally:
            release.set()
            for task in (rebuilding, reached):
                if task is not None and not task.done():
                    task.cancel()
            await asyncio.gather(*(task for task in (rebuilding, reached) if task is not None),
                                 return_exceptions=True)
            await engine.dispose()


async def test_parameter_selection_reuses_only_matching_operand_results():
    """Actual typed session values separate secured inputs."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", output_shape="row_aligned",
                          root_compatibility="rollup")
        async with factory() as db:
            db.add(ModelParameter(
                model_id=ids.root_model, name="@RegionSelection", param_type="number",
                default_value=101, allowed_values=[101, 202],
            ))
            await db.flush()
            published = await snapshot_model(ids.root_model, db)
            version = await db.get(ModelVersion, ids.root_version)
            version.snapshot_json = published
            await db.commit()
        invalidate(ids.root_model)
        authored_sql = (
            'SELECT "shared_region", SUM("combined_value") AS "combined_value" '
            'FROM "phase3orders" WHERE "shared_region" = @RegionSelection '
            'GROUP BY "shared_region"'
        )
        input_ids_by_value, fingerprints, secured_keys = {}, {}, {}
        receipt_ids = set()
        for value in (101, 101, 202, 202, 101):
            before_inputs = {g.generation_id for g in await _published_runtime_generations(ids)}
            request = routes.ExecuteRequest(
                model_id=str(ids.root_model), protocol="jdbc", client_kind="agent",
                raw_query=authored_sql, session_vars={"app.regionselection": str(value)},
            )
            assert request.raw_query == authored_sql
            response = await _execute(factory, ids, principal=None, request=request)
            assert response.rows == [{
                "shared_region": value,
                "combined_value": Decimal("15.00" if value == 101 else "107.00"),
            }]
            assert response.columns == ["shared_region", "combined_value"]
            assert response.rows_returned == 1 and response.truncated is False
            assert response.route_type == "composite"
            assert request.resolved_parameters == {"@RegionSelection": value}
            receipt = await _read_runtime_parent_receipt(response, ids)
            assert response.receipt_id not in receipt_ids
            receipt_ids.add(response.receipt_id)
            assert receipt.payload["request"]["resolved_parameters"] == {"@RegionSelection": value}
            assert receipt.payload["request"]["filters"] == [{
                "dimension_name": "shared_region", "operator": "eq", "value": value,
                "like_escape": None, "conformed_dimension_id": str(ids.conformed_region),
            }]
            observed_inputs = {uuid.UUID(g["generation_id"])
                               for g in receipt.payload["observation"]["generations"]}
            assert len(observed_inputs) == 2 and len(receipt.payload["children"]) == 2
            after_input_rows = await _published_runtime_generations(ids)
            after_inputs = {g.generation_id for g in after_input_rows}
            fingerprint = receipt.payload["request"]["fingerprint"]
            actual_keys = {g.model_id: g.semantic_fingerprint for g in after_input_rows
                           if g.generation_id in observed_inputs}
            assert set(actual_keys) == {ids.root_model, ids.other_model}
            assert all(actual_keys.values())
            if value not in input_ids_by_value:
                assert observed_inputs.isdisjoint(before_inputs)
                assert after_inputs == before_inputs | observed_inputs
                input_ids_by_value[value] = observed_inputs
                fingerprints[value] = fingerprint
                secured_keys[value] = actual_keys
                assert all(child["payload"]["observation"]["source"] is not None
                           for child in receipt.payload["children"])
            else:
                assert observed_inputs == input_ids_by_value[value]
                assert after_inputs == before_inputs
                assert fingerprint == fingerprints[value]
                assert actual_keys == secured_keys[value]
                assert all(child["payload"]["observation"]["source"] is None
                           for child in receipt.payload["children"])
        assert len(receipt_ids) == 5 and len(after_inputs) == 4
        # The report-shape owner deliberately excludes filter values. The
        # working-table owner uses the final secured SQL instead, so both
        # operands' actual value-aware keys must differ across selections.
        assert fingerprints[101] == fingerprints[202]
        assert all(secured_keys[101][model_id] != secured_keys[202][model_id]
                   for model_id in (ids.root_model, ids.other_model))
        async with factory() as db:
            version = await db.get(ModelVersion, ids.root_version)
            assert version.snapshot_json == published


async def test_top_n_over_an_answer_larger_than_the_cap_is_never_ranked_on_a_stored_prefix():
    """Bug-10449 (T20-A6-01): each operand fits the result cap (3 rows) but their
    aligned answer has 6 keys. Top-N ranks the complete aligned input before
    applying the result window and equals the direct source answer, cold and
    warm, in both directions."""
    from shared.db.models import ModelSetting
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(
            factory, schema, operator="add", output_shape="row_aligned",
            root_compatibility="rollup",
            root_rows=[{"r": key, "v": Decimal(key)} for key in (1, 2, 3)],
            other_rows=[{"r": key, "v": Decimal(key)} for key in (4, 5, 6)],
        )

        async with factory() as db:
            db.add(ModelSetting(model_id=ids.root_model, key="result.max_rows", value_json=3))
            await db.commit()

        def top1(direction: str, force_route: str | None) -> routes.ExecuteRequest:
            return routes.ExecuteRequest(
                model_id=str(ids.root_model), protocol="jdbc", client_kind="agent",
                force_route=force_route,
                raw_query=(
                    'SELECT "shared_region", SUM("combined_value") AS "combined_value" '
                    'FROM "phase3orders" GROUP BY "shared_region" '
                    f'ORDER BY "shared_region" {direction} LIMIT 1'
                ),
            )

        for direction, expected_key in (("DESC", 6), ("ASC", 1)):
            source = await _execute(factory, ids, principal=None,
                                    request=top1(direction, "source"))
            cold = await _execute(factory, ids, principal=None,
                                  request=top1(direction, None))
            warm = await _execute(factory, ids, principal=None,
                                  request=top1(direction, None))
            assert [int(r["shared_region"]) for r in source.rows] == [expected_key]
            assert cold.rows == source.rows
            assert warm.rows == source.rows



@pytest.mark.parametrize("output_shape", ["row_aligned", "scalar"])
async def test_narrowed_access_never_reads_the_wider_working_table(output_shape):
    """Bug-10312 acceptance: the working tables are built while no row-security rule
    applies; then a rule is switched on for the same user, Persona and model (no id
    changes). The next query must not read the wider tables: it rebuilds the secured
    root operand, applies the rule and equals a fresh source answer."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", output_shape=output_shape,
                          root_compatibility="rollup")
        # The scalar fixture seeds an enabled EMEA rule; this case explicitly
        # starts wide, then narrows the same principal and model below.
        async with factory() as db:
            rule = await db.get(RowSecurityRule, ids.root_rule)
            rule.is_enabled = False
            await db.commit()
        restricted = _ADMIN_PRINCIPAL
        wide_response = await _execute(factory, ids, principal=restricted, request=_reuse_request(ids))
        wide = {g.generation_id for g in await _published_runtime_generations(ids)}

        async with factory() as db:
            rule = await db.get(RowSecurityRule, ids.root_rule)
            rule.is_enabled = True
            rule.predicate_expression = (
                "in('sales_region_key', '101')" if output_shape == "row_aligned"
                else "in('region', 'EMEA')"
            )
            await db.commit()
        routes._cache.clear()

        narrowed = await _execute(factory, ids, principal=restricted, request=_reuse_request(ids))
        after = {g.generation_id for g in await _published_runtime_generations(ids)}
        fresh = await _execute(factory, ids, principal=restricted,
                               request=_reuse_request(ids, force_route="source"))

        assert wide_response.security_rules_applied in (None, [])
        assert str(ids.root_rule) in (narrowed.security_rules_applied or [])
        assert _sorted_rows(narrowed) == _sorted_rows(fresh)
        assert _sorted_rows(narrowed) != _sorted_rows(wide_response)
        if output_shape in {"scalar", "measure"}:
            assert narrowed.rows == [{"combined_value": Decimal("22.00")}]
        # The secured root operand missed, so every operand is re-run (Lane 6,
        # option C: all warm or all fresh — one point in time).
        assert len(after - wide) == 2


@pytest.mark.parametrize("output_shape", ["row_aligned"])
async def test_one_cold_operand_reruns_every_operand(output_shape):
    """Lane 6 (owner, option C): a warm table is never combined with a freshly run
    operand; one operand outside its admission window re-runs them all."""
    from sqlalchemy import text as _sql

    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", output_shape=output_shape,
                          root_compatibility="rollup")
        first = await _execute(factory, ids, principal=None, request=_reuse_request(ids))
        before = sorted(await _published_runtime_generations(ids), key=lambda g: str(g.generation_id))
        assert len(before) == 2
        engine = create_async_engine(_RUNTIME_URL, future=True)
        try:
            async with engine.begin() as conn:
                await conn.execute(_sql(
                    "UPDATE workarea.generations SET admit_until = now() - interval '1 second' "
                    "WHERE generation_id = :g"
                ), {"g": before[0].generation_id})
        finally:
            await engine.dispose()
        second = await _execute(factory, ids, principal=None, request=_reuse_request(ids))
        after = {g.generation_id for g in await _published_runtime_generations(ids)}

        assert _sorted_rows(second) == _sorted_rows(first)
        # Both operands were rebuilt, including the one whose table was still warm.
        assert len(after - {g.generation_id for g in before}) == 2


@pytest.mark.parametrize("output_shape", ["row_aligned"])
async def test_source_request_never_reuses_a_working_table(output_shape):
    """Bug-10313: "run on source now" always reads the source."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", output_shape=output_shape,
                          root_compatibility="rollup")
        await _execute(factory, ids, principal=None, request=_reuse_request(ids))
        before = {g.generation_id for g in await _published_runtime_generations(ids)}
        await _execute(factory, ids, principal=None, request=_reuse_request(ids, force_route="source"))
        after = {g.generation_id for g in await _published_runtime_generations(ids)}

        assert len(before) == 2 and len(after - before) == 2


@pytest.mark.parametrize("output_shape", ["row_aligned"])
async def test_working_table_from_before_a_database_restart_is_not_reused(output_shape):
    """Bug-10314: a table built in an earlier database incarnation is never served."""
    from sqlalchemy import text as _sql

    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", output_shape=output_shape,
                          root_compatibility="rollup")
        first = await _execute(factory, ids, principal=None, request=_reuse_request(ids))
        before = {g.generation_id for g in await _published_runtime_generations(ids)}
        engine = create_async_engine(_RUNTIME_URL, future=True)
        try:
            async with engine.begin() as conn:
                await conn.execute(_sql(
                    "UPDATE workarea.generations SET database_started_at = "
                    "database_started_at - interval '1 day' WHERE project_id = :p"
                ), {"p": ids.project})
        finally:
            await engine.dispose()
        second = await _execute(factory, ids, principal=None, request=_reuse_request(ids))
        after = {g.generation_id for g in await _published_runtime_generations(ids)}

        assert _sorted_rows(second) == _sorted_rows(first)
        assert len(after - before) == 2  # both operands rebuilt in the live incarnation


@pytest.mark.parametrize("output_shape", ["scalar"])
@pytest.mark.parametrize("change_kind", ["data_epoch", "source_connection"])
async def test_total_reuse_rebuilds_after_data_or_source_identity_changes(output_shape, change_kind):
    """Bug-11082: the existing secured identity also fences zero-key totals."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", output_shape=output_shape)
        first = await _execute(factory, ids, principal=None, request=_reuse_request(ids))
        before = {g.generation_id for g in await _published_runtime_generations(ids)}
        expected = Decimal("122.00")
        assert first.rows == [{"combined_value": expected}]
        assert len(before) == 2

        async with factory() as db:
            if change_kind == "data_epoch":
                # Owned physical rows, followed by the normal refresh identity.
                await db.execute(text(
                    f'UPDATE "{schema}".phase3_orders_fact SET value = value + 1.50 WHERE value = 8.00'
                ))
                model = await db.get(Model, ids.root_model)
                model.data_epoch = int(model.data_epoch or 0) + 1
                expected = Decimal("123.50")
            else:
                old = await db.get(ProjectConnection, ids.connection)
                replacement = ProjectConnection(
                    id=uuid.uuid4(), project_id=ids.project, display_name="repointed-owned-source",
                    connection_type=old.connection_type,
                    encrypted_credentials=old.encrypted_credentials, config=dict(old.config),
                )
                db.add(replacement)
                await db.flush()
                source = await db.get(DataSource, ids.root_source)
                source.project_connection_id = replacement.id
            await db.commit()

        second = await _execute(factory, ids, principal=None, request=_reuse_request(ids))
        after = {g.generation_id for g in await _published_runtime_generations(ids)}
        assert second.rows == [{"combined_value": expected}]
        assert len(after - before) == 2  # one identity miss re-executes both inputs
        third = await _execute(factory, ids, principal=None, request=_reuse_request(ids))
        assert third.rows == second.rows
        assert {g.generation_id for g in await _published_runtime_generations(ids)} == after
        assert len({first.receipt_id, second.receipt_id, third.receipt_id}) == 3


@pytest.mark.parametrize("output_shape", ["scalar"])
async def test_total_null_result_is_reused_as_one_row(output_shape):
    """Bug-11082: a missing numeric value is still one valid total row."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", output_shape=output_shape,
                          root_rows=[{"r": "EMEA", "v": None}])
        first = await _execute(factory, ids, principal=None, request=_reuse_request(ids))
        operands = {g.generation_id for g in await _published_runtime_generations(ids)}
        second = await _execute(factory, ids, principal=None, request=_reuse_request(ids))
        assert first.rows == second.rows == [{"combined_value": None}]
        assert first.columns == second.columns == ["combined_value"]
        assert {g.generation_id for g in await _published_runtime_generations(ids)} == operands
        assert first.receipt_id != second.receipt_id


@pytest.mark.parametrize("output_shape", ["scalar"])
async def test_total_reuse_rebuilds_when_an_operand_is_removed(output_shape):
    """A missing input generation forces fresh composition from all operands."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", output_shape=output_shape)
        first = await _execute(factory, ids, principal=None, request=_reuse_request(ids))
        before = await _published_runtime_generations(ids)
        before_ids = {g.generation_id for g in before}
        engine = create_async_engine(_RUNTIME_URL, future=True)
        try:
            await retire_workarea_generation(
                before[0].generation_id,
                session_factory=async_sessionmaker(engine, expire_on_commit=False),
            )
        finally:
            await engine.dispose()
        second = await _execute(factory, ids, principal=None, request=_reuse_request(ids))
        after_ids = {g.generation_id for g in await _published_runtime_generations(ids)}
        assert first.rows == second.rows == [{"combined_value": Decimal("122.00")}]
        assert len(after_ids - before_ids) == 2
        assert first.receipt_id != second.receipt_id


@pytest.mark.parametrize("output_shape", ["scalar"])
async def test_total_user_mapping_changes_are_read_without_reuse(output_shape):
    """Bug-11082: a mapping-row change does not change SQL, so reuse is forbidden."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(
            factory, schema, operator="add", output_shape=output_shape,
            root_rows=[{"r": "EMEA", "v": Decimal("100.00")},
                       {"r": "APAC", "v": Decimal("777.00")}],
        )
        await _enable_user_mapping_rule(factory, schema, ids)
        principal = _ADMIN_PRINCIPAL
        first = await _execute(factory, ids, principal=principal, request=_reuse_request(ids))
        before = {g.generation_id for g in await _published_runtime_generations(ids)}
        second = await _execute(factory, ids, principal=principal, request=_reuse_request(ids))
        repeated = {g.generation_id for g in await _published_runtime_generations(ids)}
        assert first.rows == second.rows == [{"combined_value": Decimal("110.00")}]
        assert len(repeated - before) == 1
        receipt = await _read_runtime_parent_receipt(second, ids)
        assert len(receipt.payload["children"]) == 2
        assert all(child["payload"]["observation"]["source"] is not None for child in receipt.payload["children"])
        async with factory() as db:
            await db.execute(text(
                f'UPDATE "{schema}".phase3_user_region_map SET region = :region WHERE user_id = :user'
            ), {"region": "APAC", "user": _USER})
            await db.commit()
        changed = await _execute(factory, ids, principal=principal, request=_reuse_request(ids))
        assert changed.rows == [{"combined_value": Decimal("787.00")}]
        async with factory() as db:
            await db.execute(text(
                f'DELETE FROM "{schema}".phase3_user_region_map WHERE user_id = :user'
            ), {"user": _USER})
            await db.commit()
        withdrawn = await _execute(factory, ids, principal=principal, request=_reuse_request(ids))
        assert withdrawn.rows == [{"combined_value": None}]
        generations = await _published_runtime_generations(ids)
        assert len(generations) == 4
        assert all(g.model_id == ids.other_model for g in generations)
        assert len({first.receipt_id, second.receipt_id, changed.receipt_id, withdrawn.receipt_id}) == 4



@pytest.mark.parametrize("apply_rls", [False, True])
async def test_selected_root_alias_keeps_known_value_and_canonical_receipt_identity(apply_rls):
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add")
        alias_ids = await _publish_root_table_alias(factory, ids)
        principal = _ADMIN_PRINCIPAL if apply_rls else None
        response = await _execute(factory, ids, principal=principal, request=_request(ids))

        assert response.rows == [{"combined_value": Decimal("22.00" if apply_rls else "122.00")}]
        assert response.security_rules_applied == ([str(ids.root_rule)] if apply_rls else [])
        assert response.columns == ["combined_value"]
        assert response.route_type == "composite"
        assert response.receipt_id
        receipt = await _read_runtime_parent_receipt(response, ids)
        operands = receipt.payload["binding"]["operands"]
        root_operand = next(
            operand
            for operand in operands
            if operand["model_id"] == str(ids.root_model)
        )
        assert root_operand["fact_group_id"] == str(ids.root_group)
        assert root_operand["measure_id"] == str(ids.root_measure)

        async with factory() as db:
            canonical = await db.get(ModelTable, ids.root_table)
            canonical_value = await db.get(ModelColumn, ids.root_value)
            binding = await db.get(FactGroupTableBinding, ids.root_binding)
            assert canonical is not None
            assert canonical_value is not None
            assert binding is not None
            assert canonical.alias_of_table_id is None
            assert canonical.physical_name == f"{schema}.phase3_orders_fact"
            assert canonical_value.model_table_id == ids.root_table
            assert binding.model_table_id == alias_ids.table
_COMPLEX_RANKED_TOTALS = (
    "WITH t AS (SELECT region, SUM(value) AS total FROM phase3orders GROUP BY region) "
    "SELECT region, total, RANK() OVER (ORDER BY total DESC) AS place FROM t ORDER BY place"
)


@pytest.mark.parametrize("force_route", ["source", "aggregate", "pocket", "raw"])
async def test_complex_sql_honours_forced_route_identity_and_refusals(force_route):
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", root_rows=[{"r": "UK", "v": 10}])
        # A child aggregate is available: forced aggregate still cannot turn
        # the complete windowed statement into a composite answer.
        await _seed_sales_aggregate(
            factory, schema, ids, grain=("region",), measure_name="value", statistics=("sum", "count"),
        )
        request = routes.ExecuteRequest(
            model_id=str(ids.root_model), protocol="jdbc", raw_query=_COMPLEX_RANKED_TOTALS,
            force_route=force_route,
        )
        if force_route in {"aggregate", "pocket"}:
            with pytest.raises(HTTPException) as refused:
                await _execute(factory, ids, principal=None, request=request)
            assert refused.value.status_code == 422
            assert refused.value.detail["error_type"] == "no_aggregate_match"
        else:
            response = await _execute(factory, ids, principal=None, request=request)
            assert response.route_type == "source"
            assert response.rows == [{"region": "UK", "total": Decimal(10), "place": 1}]
            assert not response.part_receipt_ids
        assert await _live_generation_count() == 0


async def _live_generation_count() -> int:
    runtime_engine = create_async_engine(_RUNTIME_URL, future=True)
    try:
        async with runtime_engine.connect() as conn:
            return int((await conn.execute(
                select(func.count()).select_from(WorkareaGeneration).where(
                    WorkareaGeneration.tenant_id == _TENANT,
                    WorkareaGeneration.state != "RETIRED",
                )
            )).scalar_one())
    finally:
        await runtime_engine.dispose()


@pytest.mark.parametrize("dialect", ["postgres", "snowflake"])
@pytest.mark.parametrize("value", [
    Decimal("9999999999999999999999999999.999999999"),
    Decimal("99999999999999999999999999999.999999999"),
])
async def test_decimal_boundary_calculations_retain_source_values_and_errors(value, dialect, monkeypatch):
    """Real PostgreSQL source/runtime, bounded decimal success and overflow.

    The input dialects support precision-bearing casts. A PostgreSQL
    NUMERIC(38,9) cast supplies a real bounded source error here.
    Authored dialect does not prove source type provenance.
    """
    from src.composition import complex_sql_split

    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", root_rows=[{"r": "UK", "v": value}])
        raw = (
            "SELECT CAST(s * 10 AS DECIMAL(38,9)) AS n "
            "FROM (SELECT SUM(value) AS s FROM phase3orders) t"
        )
        oracle_sql = (
            "SELECT CAST(SUM(value) * 10 AS NUMERIC(38,9)) AS n "
            f'FROM "{schema}".phase3_orders_fact'
        )
        overflows = value.adjusted() == 28
        async with factory() as db:
            if overflows:
                with pytest.raises(DBAPIError, match="numeric field overflow"):
                    await db.execute(text(oracle_sql))
                await db.rollback()
            else:
                expected = (await db.execute(text(oracle_sql))).scalar_one()
        # Unbounded PostgreSQL arithmetic succeeds beyond the source bound.
        runtime_engine = create_async_engine(_RUNTIME_URL)
        try:
            async with runtime_engine.connect() as conn:
                unbounded = (await conn.execute(text(
                    "SELECT CAST(:value AS NUMERIC) * 10"
                ), {"value": str(value)})).scalar_one()
                assert unbounded > value
        finally:
            await runtime_engine.dispose()
        reserve = AsyncMock(side_effect=AssertionError("unproven arithmetic cannot stage"))
        monkeypatch.setattr(complex_sql_split, "reserve_workarea_generation", reserve)
        request = routes.ExecuteRequest(
            model_id=str(ids.root_model), protocol="jdbc", raw_query=raw, dialect=dialect,
        )
        if overflows:
            with pytest.raises(HTTPException) as refused:
                await _execute(factory, ids, principal=None, request=request)
            assert refused.value.status_code == 422
            assert "22003" in str(refused.value.detail)
        else:
            response = await _execute(factory, ids, principal=None, request=request)
            assert response.route_type == "source"
            assert response.rows == [{"n": expected}]
        reserve.assert_not_awaited()
        assert await _live_generation_count() == 0


@pytest.mark.parametrize("input_dialect", ["postgres", "snowflake"])
@pytest.mark.parametrize("expression, oracle", [
    ("BITSHIFTLEFT(1, 31)", "1 << 31"),
    ("BITSHIFTLEFT(1, 32)", "1 << 32"),
    ("BITSHIFTLEFT(1, 63)", "1 << 63"),
    ("BITSHIFTLEFT(1, 64)", "1 << 64"),
    ("BITSHIFTRIGHT(-1, 1)", "-1 >> 1"),
    ("BITSHIFTRIGHT(-1, 64)", "-1 >> 64"),
])
async def test_authored_shifts_keep_automatic_and_forced_source_execution_together(input_dialect, expression, oracle):
    """Exercise real source execution and prove the outer step never stages.

    This fixture's source is PostgreSQL. It proves route/value parity with
    foreign-authored SQL, not native Snowflake's integer result semantics.
    """
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", root_rows=[{"r": "UK", "v": 10}])
        async with factory() as db:
            expected = (await db.execute(text(f"SELECT {oracle}"))).scalar_one()
        request = routes.ExecuteRequest(
            model_id=str(ids.root_model), protocol="jdbc", dialect=input_dialect,
            raw_query=f"SELECT {oracle if input_dialect == 'postgres' else expression} AS flags "
            "FROM (SELECT SUM(value) AS s FROM phase3orders) t",
        )
        automatic = await _execute(factory, ids, principal=None, request=request)
        forced = await _execute(factory, ids, principal=None,
                                request=request.model_copy(update={"force_route": "source"}))
        assert automatic.rows == forced.rows == [{"flags": expected}]
        assert automatic.route_type == forced.route_type == "source"
        assert not automatic.part_receipt_ids and not forced.part_receipt_ids
        assert await _live_generation_count() == 0


@pytest.mark.parametrize("expression", [
    "1 << 31", "1 << 32", "1 << 63", "1 << 64",
    "-1 >> 1", "-1 >> 64", "CAST(1 AS BIGINT) << 32",
    "(CASE WHEN s > 0 THEN 1 ELSE 0 END) << 32",
])
async def test_postgresql_shifts_dispatch_the_same_whole_statement_to_snowflake(expression, monkeypatch):
    """Real catalog/binding/rendering; stop at I/O, without simulating Snowflake values."""
    from sqlglot import exp, parse_one
    from src.execution import dispatcher

    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", root_rows=[{"r": "UK", "v": 10}])
        async with factory() as db:
            connection = await db.get(ProjectConnection, ids.connection)
            connection.connection_type = "snowflake"
            source = await db.get(DataSource, ids.root_source)
            source.source_type = "snowflake"
            await db.flush()
            version = await db.get(ModelVersion, ids.root_version)
            version.snapshot_json = await snapshot_model(ids.root_model, db)
            await db.commit()
        invalidate(ids.root_model)
        dispatched = []

        async def observe_source(connection, sql, **kwargs):
            dispatched.append((connection.id, connection.connection_type, sql))
            raise HTTPException(status_code=503, detail="Source transport boundary reached")

        monkeypatch.setattr(dispatcher, "execute_routed_query", observe_source)
        request = routes.ExecuteRequest(
            model_id=str(ids.root_model), protocol="jdbc", dialect="postgres",
            raw_query=f"SELECT {expression} AS flags FROM (SELECT SUM(value) AS s FROM phase3orders) t",
        )
        for force_route in (None, "source"):
            with pytest.raises(HTTPException) as stopped:
                await _execute(factory, ids, principal=None,
                               request=request.model_copy(update={"force_route": force_route}))
            assert stopped.value.status_code == 503
        assert len(dispatched) == 2
        assert dispatched[0] == dispatched[1]
        connection_id, dialect, sql = dispatched[0]
        assert connection_id == ids.connection and dialect == "snowflake"
        statement = parse_one(sql, read="snowflake")
        shift = statement.find(exp.BitwiseLeftShift, exp.BitwiseRightShift)
        assert shift is not None
        assert shift == parse_one(f"SELECT {expression}", read="postgres").expressions[0]
        assert statement.find(exp.Sum) is not None
        assert not any(table.name == "phase3orders" for table in statement.find_all(exp.Table))
        assert await _live_generation_count() == 0


@pytest.mark.parametrize("with_aggregate", [False, True])
async def test_bug11575_complex_sql_is_answered_from_governed_parts(with_aggregate, monkeypatch):
    """Bug-12548/Bug-12421/Bug-11705: plan and run the same governed part.

    Owner ruling 2026-10-17: the CTE body is answered as a query of its own
    (from the aggregate when one is ready, else the source), staged in a
    working table, and the window runs over it in the working area. The
    answer equals the one-statement source answer and no working table is
    left behind."""
    from src.composition import complex_sql_split

    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", root_rows=[
            {"r": "UK", "v": 10}, {"r": "UK", "v": 10}, {"r": "US", "v": 30},
        ])
        if with_aggregate:
            await _seed_sales_aggregate(
                factory, schema, ids, grain=("region",), measure_name="value",
                statistics=("sum", "count"),
            )
        request = routes.ExecuteRequest(
            model_id=str(ids.root_model), protocol="jdbc", raw_query=_COMPLEX_RANKED_TOTALS,
        )
        split = await _execute(factory, ids, principal=None, request=request)
        expected = [
            {"region": "US", "total": 30, "place": 1},
            {"region": "UK", "total": 20, "place": 2},
        ]
        async with factory() as db:
            explanation = await routes._handle_explain(request, db, include_trace=False)
            assert explanation.route_type == "composite"
            child_plans = [step for step in explanation.composition_steps if step["role"] == "part"]
            assert [step["route_type"] for step in child_plans] == ["aggregate" if with_aggregate else "source"]
            assert all(step["conditional"] for step in child_plans)
            # Refresh callers still receive an executable whole-source SELECT.
            assert [dict(row) for row in (await db.execute(text(explanation.rewritten_query))).mappings()] == expected
            # The same shared preparation must carry a structured lattice to
            # real SQL, including its total row and grouping discriminator.
            lattice = await routes._handle_explain(routes.ExecuteRequest(
                model_id=str(ids.root_model), protocol="jdbc", force_route="source", canonical_sql=True,
                raw_query="SELECT region, SUM(value) AS total FROM phase3orders GROUP BY region",
                grouping_sets=[["region"], []],
            ), db, include_trace=False)
            grouped = (await db.execute(text(lattice.rewritten_query))).mappings().all()
            marker = routes.grouping_marker_name("region")
            assert {(row["region"], row["total"], row[marker]) for row in grouped} == {
                ("UK", 20, 0), ("US", 30, 0), (None, 50, 1),
            }
        assert split.route_type == "composite"
        assert split.rows == expected
        assert split.reason.endswith("aggregate" if with_aggregate else "source")
        client, headers = await _disclosure_client(factory, ids, monkeypatch)
        async with client:
            viewer = await client.post("/execute", json=request.model_dump(mode="json"),
                                       headers=headers["model_viewer"])
        assert viewer.status_code == 200, viewer.text
        viewer_result = viewer.json()
        expected_route = "aggregate" if with_aggregate else "source"
        assert viewer_result["route_type"] == "composite"
        assert f"Part routes: {expected_route}." in viewer_result["reason"]
        assert [part["route_type"] for part in viewer_result["part_routes"]] == [expected_route]
        assert viewer_result["aggregate_id"] is None and viewer_result["routed_sql"] is None
        assert len(split.part_receipt_ids) == 1
        assert split.receipt_id and split.receipt_id not in split.part_receipt_ids
        assert await _live_generation_count() == 0

        monkeypatch.setattr(complex_sql_split, "answer_in_parts", AsyncMock(return_value=None))
        whole = await _execute(factory, ids, principal=None, request=request)
        assert whole.route_type == "source"
        assert whole.rows == expected
        # Bug-11771: the composite answer names the deployment its parts read.
        assert split.executed_deployed_version_id is not None
        assert (split.executed_deployed_version_id, split.executed_deploy_epoch) == (
            whole.executed_deployed_version_id, whole.executed_deploy_epoch,
        )
        if with_aggregate:
            assert split.freshness is not None and not split.freshness.is_live
        else:
            assert split.freshness == routes.ResultFreshness(is_live=True, is_stale=False)


async def test_split_and_source_return_the_same_governed_metadata_for_derived_aliases():
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", root_rows=[
            {"r": "UK", "v": 10}, {"r": "UK", "v": 10}, {"r": "US", "v": 30},
        ])
        async with factory() as db:
            (await db.get(Measure, ids.root_measure)).format = "decimal_2dp"
            await db.flush()
            version = await db.get(ModelVersion, ids.root_version)
            version.snapshot_json = await snapshot_model(ids.root_model, db)
            await db.commit()
        invalidate(ids.root_model)
        request = routes.ExecuteRequest(
            model_id=str(ids.root_model), protocol="jdbc", raw_query=(
                'SELECT * FROM (SELECT region, SUM(value) AS total FROM phase3orders GROUP BY region)'
                ' q("Member", renamed_total)'
            ),
        )
        split = await _execute(factory, ids, principal=None, request=request)
        assert split.route_type == "composite"
        source = await _execute(factory, ids, principal=None, request=request.model_copy(
            update={"force_route": "source"},
        ))
        assert source.route_type == "source"
        for answer in (split, source):
            assert answer.columns == ["Member", "renamed_total"]
            assert {row["Member"]: row["renamed_total"] for row in answer.rows} == {"UK": 20, "US": 30}
            assert answer.column_types == {"Member": "text"}
            assert set(answer.output_measures) == {"renamed_total"}
            assert answer.output_measures["renamed_total"].measure_id == str(ids.root_measure)
            assert answer.output_measures["renamed_total"].format == "decimal_2dp"


@pytest.mark.parametrize("expression", ["EXTRACT(EPOCH FROM statement_timestamp())", "CURRENT_DATE"])
async def test_clock_parts_retain_single_statement_values_and_counts(expression):
    """F1 / Bug-12359: clock reads stay whole, including an exact numeric timestamp."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", root_rows=[
            {"r": "UK", "v": 10}, {"r": "UK", "v": 20}, {"r": "US", "v": 30},
        ])
        part = f"SELECT MIN({expression}) AS at, COUNT(*) AS n FROM {{relation}}"
        statement = (
            "WITH a AS ({part}), b AS ({part}) "
            "SELECT CASE WHEN a.at = b.at THEN 1 ELSE 0 END AS same_statement, "
            "a.n AS n, b.n AS other_n FROM a CROSS JOIN b"
        )
        async with factory() as db:
            oracle = (await db.execute(text(statement.format(
                part=part.format(relation=f'"{schema}".phase3_orders_fact'),
            )))).mappings().all()
        expected = [dict(row) for row in oracle]
        assert expected == [{"same_statement": 1, "n": 3, "other_n": 3}]
        response = await _execute(factory, ids, principal=None, request=routes.ExecuteRequest(
            model_id=str(ids.root_model), protocol="jdbc",
            raw_query=statement.format(part=part.format(relation="phase3orders")),
        ))
        assert response.route_type == "source"
        assert response.rows == expected
        assert not response.part_receipt_ids
        assert await _live_generation_count() == 0


@pytest.mark.parametrize("with_aggregate", [False, True])
async def test_grouped_cte_without_aggregate_projection_uses_governed_parts(with_aggregate, monkeypatch):
    """F5: GROUP BY alone supplies a grouped model read; duplicates still collapse."""
    from src.composition import complex_sql_split

    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", root_rows=[
            {"r": "UK", "v": 10}, {"r": "UK", "v": 20}, {"r": "US", "v": 30},
        ])
        if with_aggregate:
            await _seed_sales_aggregate(
                factory, schema, ids, grain=("region",), measure_name="value",
                statistics=("sum", "count"),
            )
        request = routes.ExecuteRequest(
            model_id=str(ids.root_model), protocol="jdbc",
            raw_query="WITH t AS (SELECT region FROM phase3orders GROUP BY region) SELECT region FROM t",
        )
        split = await _execute(factory, ids, principal=None, request=request)
        assert split.route_type == "composite"
        assert sorted(split.rows, key=lambda row: row["region"]) == [{"region": "UK"}, {"region": "US"}]
        assert len(split.part_receipt_ids) == 1
        monkeypatch.setattr(complex_sql_split, "answer_in_parts", AsyncMock(return_value=None))
        whole = await _execute(factory, ids, principal=None, request=request)
        assert whole.route_type == "source"
        assert sorted(whole.rows, key=lambda row: row["region"]) == sorted(
            split.rows, key=lambda row: row["region"],
        )
        assert await _live_generation_count() == 0


@pytest.mark.parametrize("explicit_suffix", [False, True])
async def test_split_duplicate_output_labels_keep_every_position(explicit_suffix, monkeypatch):
    """Split and source preserve duplicate labels and explicit suffixes (Bug-11845, Bug-17787)."""
    from src.composition import complex_sql_split

    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", root_rows=[
            {"r": "UK", "v": 10}, {"r": "US", "v": 20},
        ])
        request = routes.ExecuteRequest(
            model_id=str(ids.root_model), protocol="jdbc", raw_query=(
                "SELECT a.s, b.s" + (", a.s AS s_1" if explicit_suffix else "")
                + " FROM (SELECT SUM(value) AS s FROM phase3orders WHERE region = 'UK') a"
                " CROSS JOIN (SELECT SUM(value) AS s FROM phase3orders WHERE region = 'US') b"
            ),
        )
        split = await _execute(factory, ids, principal=None, request=request)
        monkeypatch.setattr(complex_sql_split, "answer_in_parts", AsyncMock(return_value=None))
        whole = await _execute(factory, ids, principal=None, request=request)
        columns = ["s", "s_2", "s_1"] if explicit_suffix else ["s", "s_1"]
        expected = [{"s": 10, "s_2": 20, "s_1": 10}] if explicit_suffix else [{"s": 10, "s_1": 20}]
        # Each governed part contributes its value at the original output position.
        assert split.route_type == "composite"
        assert len(split.part_routes) == 2
        assert whole.route_type == "source"
        assert split.columns == whole.columns == columns
        assert split.rows == whole.rows == expected
        assert await _live_generation_count() == 0


@pytest.mark.parametrize("expression, source_value", [
    ("1 << 32", 4294967296), ("-1 >> 1", 9223372036854775807),
    ("1 << 64", 0), ("(CASE WHEN s > 0 THEN 1 ELSE 0 END) << 32", 4294967296),
])
async def test_authored_shifts_never_receive_postgresql_width_or_sign(expression, source_value):
    """Bug-12114: real runtime witness; live BigQuery evidence is separate."""
    from src.composition.complex_sql_split import answer_in_parts, plan_complex_split

    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", root_rows=[{"r": "UK", "v": 10}])
        plan = plan_complex_split(
            f"SELECT {expression} AS flags FROM (SELECT SUM(value) AS s FROM phase3orders) t",
            "bigquery", "phase3orders",
        )

        async def run_part(sql, limit):
            return await _execute(factory, ids, principal=None, request=routes.ExecuteRequest(
                model_id=str(ids.root_model), protocol="jdbc", dialect="bigquery",
                raw_query=sql, row_limit=limit,
            ))

        answer = None if plan is None else await answer_in_parts(
            plan, run_part, tenant_id=_TENANT, project_id=ids.project, model_id=ids.root_model,
            row_limit=None, statement_timeout_seconds=30,
        )
        assert answer is None or answer.rows == [{"flags": source_value}]
        assert answer is None
        assert await _live_generation_count() == 0


async def test_split_comparisons_keep_the_public_unavailable_note_with_mixed_cells():
    """Bug-12116: successful staging must retain the period owner's explanation."""
    from src.rewrite.period_operations import UNPROVEN_COUNTERPART_NOTE

    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add")
        values = {(2025, 1): 1, (2025, 2): 1, (2026, 1): 1, (2027, 1): 1}
        await _add_monthly_comparisons(
            factory, schema, ids, "packed", list(values), comparison_values=values,
        )
        response = await _execute(factory, ids, principal=None, request=routes.ExecuteRequest(
            model_id=str(ids.root_model), protocol="jdbc", raw_query=(
                "WITH t AS (SELECT year,period,SUM(value) AS total,SUM(prior) AS prior "
                "FROM phase3orders GROUP BY year,period) SELECT year,period,total,prior FROM t"
            ),
        ))
        assert response.route_type == "composite"
        assert len(response.part_receipt_ids) == 1
        assert len(response.rows) == 4
        assert sum(row["prior"] is None for row in response.rows) == 3
        assert [row["prior"] for row in response.rows if row["prior"] is not None] == [Decimal(150)]
        assert response.reason.count(UNPROVEN_COUNTERPART_NOTE) == 1
        assert await _live_generation_count() == 0


@pytest.mark.parametrize("shape", ["derived-reads", "cte-reads", "reused-cte"])
async def test_complex_sql_answers_each_model_read_as_its_own_part(shape, monkeypatch):
    """Bug-13654 (constitution 4.12): each model read is its own governed query.

    Parts may reflect different refresh times: a commit between two reads shows in the
    second, and the answer reports each part's route and refresh time.
    """
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", root_rows=[{"r": "UK", "v": 10}])
        part = "SELECT SUM(value) AS s FROM phase3orders"
        sources = {
            "derived-reads": f"SELECT a.s AS total, b.s AS other FROM ({part}) a CROSS JOIN ({part}) b",
            "cte-reads": f"WITH a AS ({part}), b AS ({part}) SELECT a.s AS total, b.s AS other FROM a CROSS JOIN b",
            "reused-cte": f"WITH a AS ({part}) SELECT a.s AS total, b.s AS other FROM a CROSS JOIN a b",
        }
        raw = sources[shape]

        handle_execute = routes._handle_execute
        reads = []

        async def update_after_part(body, *args, **kwargs):
            response = await handle_execute(body, *args, **kwargs)
            if body.raw_query == part:
                reads.append(response.rows[0]["s"])
                async with factory() as writer:
                    await writer.execute(text(
                        f'UPDATE "{schema}".phase3_orders_fact SET value = value + 10'
                    ))
                    await writer.commit()
                # Make the next independent read observe the committed state.
                routes._cache.clear()
            return response

        # The split's child reads call the execution owner; the direct reads
        # below call the route module's name for the same handler.
        monkeypatch.setattr(qr_query_execution, "_handle_execute", update_after_part)
        monkeypatch.setattr(routes, "_handle_execute", update_after_part)
        routes._cache.clear()
        response = await _execute(factory, ids, principal=None, request=routes.ExecuteRequest(
            model_id=str(ids.root_model), protocol="jdbc", raw_query=raw,
        ))
        assert response.route_type == "composite"
        part_count = 1 if shape == "reused-cte" else 2
        assert reads == [Decimal(10), Decimal(20)][:part_count]
        assert sorted({response.rows[0]["total"], response.rows[0]["other"]}) == reads
        assert len(response.part_receipt_ids or []) == part_count
        assert len(response.part_routes or []) == part_count
        assert await _live_generation_count() == 0


@pytest.mark.parametrize("shape", ["cte", "derived"])
async def test_secured_two_part_query_is_answered_from_governed_parts(shape):
    """Bug-12393, Bug-13654: each part keeps the row security of the whole statement."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add")
        async with factory() as db:
            expected = dict((await db.execute(text(
                f'SELECT a.s AS total, b.s AS other FROM '
                f'(SELECT SUM(value) AS s FROM "{schema}".phase3_orders_fact WHERE region = \'EMEA\') a '
                f'CROSS JOIN '
                f'(SELECT SUM(value) AS s FROM "{schema}".phase3_orders_fact WHERE region = \'EMEA\') b'
            ))).mappings().one())
        assert expected == {"total": Decimal(12), "other": Decimal(12)}


        part = "SELECT SUM(value) AS s FROM phase3orders"
        response = await _execute(
            factory, ids, principal=_ADMIN_PRINCIPAL,
            request=routes.ExecuteRequest(
                model_id=str(ids.root_model), protocol="jdbc",
                raw_query=(f"WITH a AS ({part}), b AS ({part}) SELECT a.s AS total, b.s AS other FROM a CROSS JOIN b"
                           if shape == "cte" else
                           f"SELECT a.s AS total, b.s AS other FROM ({part}) a CROSS JOIN ({part}) b"),
            ),
        )
        assert response.route_type == "composite"
        assert response.rows == [expected]
        assert response.security_rules_applied == [str(ids.root_rule)]
        assert len(response.part_receipt_ids or []) == 2
        assert await _live_generation_count() == 0


@pytest.mark.parametrize("aggregate,expected", [("SUM(value)", Decimal(12)), ("COUNT(*)", 2)])
async def test_bug12393_source_fallback_rechecks_live_security(aggregate, expected, monkeypatch):
    """The same statement rebinds current RLS/CLS and never executes a refused read."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add")
        part = f"SELECT {aggregate} AS s FROM phase3orders"
        raw = f"WITH a AS ({part}), b AS ({part}) SELECT a.s AS total, b.s AS other FROM a CROSS JOIN b"
        request = routes.ExecuteRequest(model_id=str(ids.root_model), protocol="jdbc", raw_query=raw)
        principal = _ADMIN_PRINCIPAL
        first = await _execute(factory, ids, principal=principal, request=request)
        assert first.route_type == "composite"
        assert first.rows == [{"total": expected, "other": expected}]
        assert len(first.part_receipt_ids or []) == 2
        async with factory() as db:
            rule = await db.get(RowSecurityRule, ids.root_rule)
            rule.predicate_expression = "in('region', 'APAC')"
            await db.commit()
        # No cache reset: a live policy change must govern the next request.
        changed = await _execute(factory, ids, principal=principal, request=request)
        current = Decimal(100) if aggregate == "SUM(value)" else 1
        assert changed.rows == [{"total": current, "other": current}]
        assert changed.security_rules_applied == [str(ids.root_rule)]

        source = AsyncMock(wraps=routes.execute_routed_query)
        monkeypatch.setattr(qr_routed_execution, "execute_routed_query", source)
        if aggregate == "SUM(value)":
            persona_id = await _enable_root_cls(factory, ids)
            with pytest.raises(HTTPException) as denied:
                await _execute_as_persona(factory, ids, persona_id, raw)
            assert denied.value.status_code in (403, 422)
            source.assert_not_awaited()
        async with factory() as db:
            rule = await db.get(RowSecurityRule, ids.root_rule)
            rule.predicate_expression = "in('missing_security_field', 'EMEA')"
            await db.commit()
        with pytest.raises(HTTPException) as invalid_policy:
            await _execute(factory, ids, principal=principal, request=request)
        assert invalid_policy.value.status_code == 422
        source.assert_not_awaited()
        assert await _live_generation_count() == 0


@pytest.mark.parametrize("part_count", [1, 2])
@pytest.mark.parametrize("with_aggregate", [False, True])
async def test_split_parent_row_security_evidence_matches_response_log_and_receipt(part_count, with_aggregate):
    """Bug-12551/Bug-12388/Bug-12550/Bug-12387/Bug-12117: the original query's audit must name its children's RLS rules."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add")
        if with_aggregate:
            await _seed_sales_aggregate(
                factory, schema, ids, grain=("region",), measure_name="value",
                statistics=("sum", "count"),
            )
        part = "SELECT SUM(value) AS s FROM phase3orders"
        raw = (
            f"SELECT s AS total FROM ({part}) t" if part_count == 1 else
            f"WITH a AS ({part}), b AS ({part}) SELECT a.s AS total, b.s AS other FROM a CROSS JOIN b"
        )
        response = await _execute(
            factory, ids, principal=_ADMIN_PRINCIPAL,
            request=routes.ExecuteRequest(model_id=str(ids.root_model), protocol="jdbc", raw_query=raw),
        )
        assert response.route_type == "composite"
        assert response.rows == ([{"total": Decimal(12)}] if part_count == 1 else
                                 [{"total": Decimal(12), "other": Decimal(12)}])
        assert len(response.part_receipt_ids or []) == part_count
        rule_ids = [str(ids.root_rule)]
        assert response.security_rules_applied == rule_ids
        for receipt_id in response.part_receipt_ids or []:
            child_receipt = await read_execution_receipt(
                uuid.UUID(receipt_id), tenant_id=_TENANT, project_id=ids.project, model_id=ids.root_model,
            )
            assert child_receipt is not None
            assert child_receipt.payload["security"]["rule_ids"] == rule_ids
            assert child_receipt.payload["route"]["type"] == ("aggregate" if with_aggregate else "source")
        async with factory() as db:
            parent_log = (await db.execute(select(QueryLog).where(
                QueryLog.model_id == ids.root_model, QueryLog.raw_query == raw,
            ))).scalar_one()
            assert [rule["rule_id"] for rule in parent_log.security_rules_applied] == rule_ids
            if part_count == 1:
                from shared.db.models import RouteLog
                bind = (await db.execute(select(RouteLog).where(
                    RouteLog.query_log_id == parent_log.id, RouteLog.route_stage == "bind",
                ))).scalar_one()
                refs = bind.detail["column_usage_refs"]
                assert refs is not None
                assert (str(ids.root_value), "measure") in {(r["column_id"], r["role"]) for r in refs}
                assert (str(ids.root_region), "security") in {(r["column_id"], r["role"]) for r in refs}
        receipt = await _read_runtime_parent_receipt(response, ids)
        assert receipt.payload["security"]["rule_ids"] == rule_ids
        if part_count == 1:
            from shared.db.runtime import receipt_content_hash
            origin = receipt.payload["observation"]["origin"]
            assert origin is not None
            child = origin["children"][0]
            assert child["identity"]["receipt_id"] == response.part_receipt_ids[0]
            assert child["payload"] == child_receipt.payload
            assert child["payload"]["binding"]["measures"][0]["id"] == str(ids.root_measure)
            assert child["payload"]["security"]["policy_hash"] is not None
            assert receipt.payload["security"]["policy_hash"] == receipt_content_hash([
                child["payload"]["security"]["policy_hash"],
            ])
            assert receipt.payload["security"]["retained_result_scope"] is None
        assert await _live_generation_count() == 0


@pytest.mark.parametrize("source_type", ["DATE", "TIMESTAMP"])
@pytest.mark.parametrize("expression, safe", [
    ("CAST(d AS TIMESTAMPTZ)", False),
    ("COALESCE(d, TIMESTAMPTZ '2026-01-01 00:00:00+00')", False),
    ("d = TIMESTAMPTZ '2026-01-01 00:00:00+00'", False),
    ("CAST(d AS TIMESTAMP) AT TIME ZONE 'America/New_York'", True),
])
async def test_temporal_split_matches_a_source_with_a_different_timezone(source_type, expression, safe):
    """Bug-12115: real source in New York, real runtime in UTC; no session mocks."""
    from src.composition.complex_sql_split import answer_in_parts, plan_complex_split

    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", root_rows=[{"r": "2026-01-01", "v": 10}])
        async with factory() as db:
            await db.execute(text(
                f'ALTER TABLE "{schema}".phase3_orders_fact '
                f'ALTER COLUMN region TYPE {source_type} USING region::{source_type}'
            ))
            column = await db.get(ModelColumn, ids.root_region)
            column.data_type = source_type
            version = await db.get(ModelVersion, ids.root_version)
            version.snapshot_json = await snapshot_model(ids.root_model, db)
            await db.commit()
        invalidate(ids.root_model)
        reset_request_pins()
        # Independent source calculation in a transaction-local source zone.
        # The governed part transports an unzoned date/timestamp exactly; it
        # is only the outer conversion that could reinterpret its timezone.
        async with factory() as db:
            await db.execute(text("SET LOCAL TIME ZONE 'America/New_York'"))
            oracle = (await db.execute(text(
                f'SELECT {expression} AS v FROM (SELECT region AS d, SUM(value) AS s '
                f'FROM "{schema}".phase3_orders_fact GROUP BY region) t'
            ))).mappings().all()
            expected = [dict(row) for row in oracle]
        if " = " in expression:
            assert expected == [{"v": False}]
        else:
            assert expected == [{"v": datetime(2026, 1, 1, 5, tzinfo=UTC)}]
        runtime_engine = create_async_engine(_RUNTIME_URL)
        try:
            async with runtime_engine.connect() as conn:
                assert (await conn.execute(text("SHOW TIME ZONE"))).scalar_one() in {"UTC", "Etc/UTC"}
        finally:
            await runtime_engine.dispose()

        raw = (f"SELECT {expression} AS v FROM (SELECT region AS d, SUM(value) AS s "
               "FROM phase3orders GROUP BY region) t")
        plan = plan_complex_split(raw, "postgres", "phase3orders")

        async def run_part(sql, limit):
            return await _execute(factory, ids, principal=None, request=routes.ExecuteRequest(
                model_id=str(ids.root_model), protocol="jdbc", raw_query=sql, row_limit=limit,
            ))

        answer = None if plan is None else await answer_in_parts(
            plan, run_part, tenant_id=_TENANT, project_id=ids.project, model_id=ids.root_model,
            row_limit=None, statement_timeout_seconds=30,
        )
        assert answer is None or answer.rows == expected
        assert (answer is not None) is safe
        # Also cross the complete handler boundary: an unsafe outer operation
        # is actually served by the governed source, using that source's own
        # default zone. Its independent oracle uses the same source default.
        response = await _execute(factory, ids, principal=None, request=routes.ExecuteRequest(
            model_id=str(ids.root_model), protocol="jdbc", raw_query=raw,
        ))
        async with factory() as db:
            source_rows = (await db.execute(text(
                f'SELECT {expression} AS v FROM (SELECT region AS d, SUM(value) AS s '
                f'FROM "{schema}".phase3_orders_fact GROUP BY region) t'
            ))).mappings().all()
        assert response.rows == [dict(row) for row in source_rows]
        assert response.route_type == ("composite" if safe else "source")
        assert await _live_generation_count() == 0


async def test_bigquery_sunday_week_never_returns_a_runtime_monday_bucket():
    """Bug-12055: real runtime differential; a live BigQuery check remains separate."""
    from src.composition.complex_sql_split import answer_in_parts, plan_complex_split

    sunday = date(2026, 10, 18)
    sql = "SELECT DATE_TRUNC(day, WEEK) AS week_start FROM (SELECT day, SUM(amount) AS s FROM modely GROUP BY day) t"
    plan = plan_complex_split(sql, "bigquery", "modely")
    run_part = AsyncMock(return_value=routes.ExecuteResponse(
        rows=[{"day": sunday, "s": Decimal("10")}], columns=["day", "s"],
        route_type="source", aggregate_id=None, execution_ms=0, bytes_processed=0, rows_returned=1,
    ))
    async with _isolated_catalog():
        answer = None if plan is None else await answer_in_parts(
            plan, run_part, tenant_id=_TENANT, project_id=uuid.uuid4(), model_id=uuid.uuid4(),
            row_limit=None, statement_timeout_seconds=30,
        )
        # Before the correction this really returned 2026-10-12 from the
        # PostgreSQL workarea, moving Sunday's source bucket into Monday.
        assert answer is None or answer.rows == [{"week_start": sunday}]
        assert answer is None
        run_part.assert_not_awaited()
        assert await _live_generation_count() == 0


@pytest.mark.parametrize("dialect, alias, inner_alias, reference, expected", [
    ("postgres", "GrandTotal", "s", "s", "grandtotal"),
    ("postgres", '"GrandTotal"', "s", "s", "GrandTotal"),
    ("bigquery", "GrandTotal", "s", "s", "GrandTotal"),
    ("bigquery", "`GrandTotal`", "s", "s", "GrandTotal"),
    ("bigquery", "GrandTotal", "`MixedSum`", "mixedsum", "GrandTotal"),
    ("snowflake", "GrandTotal", "s", "s", "GRANDTOTAL"),
    ("tsql", "[GrandTotal]", "s", "s", "GrandTotal"),
])
async def test_split_output_names_follow_the_authored_dialect(dialect, alias, inner_alias, reference, expected):
    """Bug-12056: final response columns and row keys are independent of PG folding."""
    from src.composition.complex_sql_split import answer_in_parts, plan_complex_split

    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", root_rows=[{"r": "UK", "v": 10}])
        plan = plan_complex_split(
            f"SELECT {reference} AS {alias} FROM (SELECT SUM(value) AS {inner_alias} FROM phase3orders) t",
            dialect, "phase3orders",
        )
        assert plan is not None

        async def run_part(sql, limit):
            return await _execute(factory, ids, principal=None, request=routes.ExecuteRequest(
                model_id=str(ids.root_model), protocol="jdbc", dialect=dialect,
                raw_query=sql, row_limit=limit,
            ))

        answer = await answer_in_parts(
            plan, run_part, tenant_id=_TENANT, project_id=ids.project, model_id=ids.root_model,
            row_limit=None, statement_timeout_seconds=30,
        )
        assert answer is not None
        assert answer.columns == [expected]
        assert answer.rows == [{expected: Decimal("10")}]
        assert await _live_generation_count() == 0


@pytest.mark.parametrize("value", [Decimal("2.5"), None], ids=["floating-value", "null-floating-value"])
async def test_floating_point_round_retains_the_source_type(value, monkeypatch):
    """Bug-11846: floating ROUND(2.5) is 2; NUMERIC ROUND(2.5) is 3."""
    from src.composition import complex_sql_split

    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", root_rows=[{"r": "UK", "v": value}])
        async with factory() as db:
            await db.execute(text(
                f'ALTER TABLE "{schema}".phase3_orders_fact '
                'ALTER COLUMN value TYPE DOUBLE PRECISION USING value::DOUBLE PRECISION'
            ))
            column = await db.get(ModelColumn, ids.root_value)
            column.data_type = "double precision"
            measure = await db.get(Measure, ids.root_measure)
            measure.data_type = "double precision"
            version = await db.get(ModelVersion, ids.root_version)
            version.snapshot_json = await snapshot_model(ids.root_model, db)
            await db.commit()
        invalidate(ids.root_model)
        reset_request_pins()
        request = routes.ExecuteRequest(model_id=str(ids.root_model), protocol="jdbc", raw_query=(
            "SELECT ROUND(COALESCE(s, 2.5)) AS rounded FROM (SELECT SUM(value) AS s FROM phase3orders) t"
        ))
        candidate = await _execute(factory, ids, principal=None, request=request)
        monkeypatch.setattr(complex_sql_split, "answer_in_parts", AsyncMock(return_value=None))
        whole = await _execute(factory, ids, principal=None, request=request)
        assert candidate.rows == whole.rows == [{"rounded": 2.0}]
        assert candidate.route_type == whole.route_type == "source"
        assert await _live_generation_count() == 0


@pytest.mark.parametrize("source_type, value, expression, expected", [
    pytest.param("CHAR(5)", "a", "LENGTH(region)", 1, id="fixed-character-padding"),
    pytest.param("TEXT", "a    ", "LENGTH(region)", 5, id="text-significant-spaces"),
    pytest.param("INTEGER", "1", "region << 32", 1, id="integer-width"),
    pytest.param("BIGINT", "1", "region << 32", 4294967296, id="bigint-width"),
    pytest.param("CHAR(5)", "a", "LENGTH(CAST(region AS TEXT))", 1, id="fixed-character-cast"),
    pytest.param("CHAR(5)", "a", "UNION ALL", [{"n": "a"}, {"n": "a"}], id="union-common-type"),
])
async def test_outer_expressions_preserve_source_sql_types(source_type, value, expression, expected, monkeypatch):
    """Bug-11846 family: storage values do not prove character or integer SQL types."""
    from src.composition import complex_sql_split

    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", root_rows=[{"r": value, "v": 10}])
        async with factory() as db:
            await db.execute(text(
                f'ALTER TABLE "{schema}".phase3_orders_fact '
                f'ALTER COLUMN region TYPE {source_type} USING region::{source_type}'
            ))
            column = await db.get(ModelColumn, ids.root_region)
            column.data_type = source_type
            version = await db.get(ModelVersion, ids.root_version)
            version.snapshot_json = await snapshot_model(ids.root_model, db)
            await db.commit()
        invalidate(ids.root_model)
        reset_request_pins()
        sql = (
            f"SELECT {expression} AS n FROM "
            "(SELECT region, SUM(value) AS s FROM phase3orders GROUP BY region) t"
        )
        if expression == "UNION ALL":
            sql = (
                "SELECT name AS n FROM (SELECT CAST(region AS TEXT) AS name, SUM(value) AS s "
                "FROM phase3orders GROUP BY CAST(region AS TEXT)) a UNION ALL "
                "SELECT region AS n FROM (SELECT region, SUM(value) AS s FROM phase3orders GROUP BY region) b"
            )
        request = routes.ExecuteRequest(model_id=str(ids.root_model), protocol="jdbc", raw_query=sql)
        candidate = await _execute(factory, ids, principal=None, request=request)
        monkeypatch.setattr(complex_sql_split, "answer_in_parts", AsyncMock(return_value=None))
        whole = await _execute(factory, ids, principal=None, request=request)
        assert candidate.rows == whole.rows == (expected if isinstance(expected, list) else [{"n": expected}])
        assert candidate.route_type == whole.route_type == "source"
        assert await _live_generation_count() == 0


@pytest.mark.parametrize("expression", ["USER", "CURRENT_ROLE"])
async def test_outer_session_identity_comes_from_the_source(expression):
    """Bug-12057: source and runtime use different PostgreSQL accounts."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", root_rows=[{"r": "UK", "v": 10}])
        async with factory() as db:
            expected = (await db.execute(text(f"SELECT {expression}"))).scalar_one()
        response = await _execute(factory, ids, principal=None, request=routes.ExecuteRequest(
            model_id=str(ids.root_model), protocol="jdbc", raw_query=(
                f"SELECT {expression} AS who FROM (SELECT SUM(value) AS s FROM phase3orders) t"
            ),
        ))
        assert response.rows == [{"who": expected}]
        assert response.route_type == "source"
        assert await _live_generation_count() == 0


@pytest.mark.parametrize("flow, fallback", [
    ("complex", False), ("complex", True), ("scalar", False), ("row_aligned", False),
], ids=["split", "part-then-source", "scalar-composite", "row-aligned-composite"])
async def test_split_source_bytes_are_accounted_once_and_summary_evidence_is_retained(flow, fallback, monkeypatch):
    """Bug-12058: real reads, observations, metrics, query logs and runtime receipts.

    PostgreSQL has no source-byte metric. Supply a deterministic observation
    at that executor return seam; the real read and accounting remain intact.
    """
    execute = routes.execute_routed_query
    physical_reads = []

    async def with_bytes(*args, **kwargs):
        rows, _bytes, columns, source = await execute(*args, **kwargs)
        physical_reads.append(100)
        return rows, 100, columns, source

    def observed_bytes():
        return sum(
            sample.value for family in routes.MODEL_BYTES_PROCESSED.collect()
            for sample in family.samples
            if sample.name.endswith("_total") and sample.labels.get("tenant") == _TENANT
        )

    def observed_requests():
        return sum(
            sample.value for family in routes.MODEL_QUERY_COUNT.collect()
            for sample in family.samples
            if sample.name.endswith("_total") and sample.labels.get("tenant") == _TENANT
        )

    monkeypatch.setattr(qr_routed_execution, "execute_routed_query", with_bytes)
    async with _isolated_catalog() as (factory, schema):
        key = 101 if flow == "row_aligned" else "UK"
        ids = await _seed(
            factory, schema, operator="add", output_shape="row_aligned" if flow == "row_aligned" else "scalar",
            root_rows=([{"r": "UK", "v": 10}, {"r": "US", "v": 20}]
                       if flow == "complex" else [{"r": key, "v": 10}]),
            other_rows=[{"r": key, "v": 3}],
        )
        sql = (
            "SELECT a.s AS uk, b.s AS us "
            "FROM (SELECT SUM(value) AS s FROM phase3orders WHERE region = 'UK') a "
            "CROSS JOIN (SELECT SUM(value) AS s FROM phase3orders WHERE region = 'US') b"
        )
        if fallback:
            sql = "SELECT SUM(CASE region WHEN 'UK' THEN s ELSE 0 END) AS uk FROM (SELECT region, SUM(value) AS s FROM phase3orders GROUP BY region) t"
        before = observed_bytes()
        requests_before = observed_requests()
        request = routes.ExecuteRequest(
            model_id=str(ids.root_model), protocol="jdbc", raw_query=sql,
        ) if flow == "complex" else None
        response = await _execute(factory, ids, principal=None, request=request)
        assert observed_bytes() - before == sum(physical_reads) == 200
        assert observed_requests() - requests_before == (1 if flow == "complex" else 2)
        assert response.route_type == ("source" if fallback else "composite")
        assert response.bytes_processed == (100 if fallback else 200)
        expected = ([{"uk": 10}] if fallback else [{"uk": 10, "us": 20}])
        if flow != "complex":
            expected = [{"shared_region": 101, "combined_value": 13}] if flow == "row_aligned" else [{"combined_value": 13}]
        assert response.rows == expected
        receipt = await read_execution_receipt(
            uuid.UUID(response.receipt_id), tenant_id=_TENANT,
            project_id=ids.project, model_id=ids.root_model,
        )
        assert receipt is not None
        assert receipt.payload["observation"]["bytes_processed"] == response.bytes_processed
        async with factory() as db:
            logged = list((await db.execute(select(QueryLog.bytes_processed))).scalars())
            if flow == "complex":
                from shared.query_log_client_kinds import INTERNAL_SPLIT_PROTOCOL

                protocols = list((await db.execute(select(QueryLog.protocol))).scalars())
                assert protocols.count(INTERNAL_SPLIT_PROTOCOL) == (1 if fallback else 2)
                assert protocols.count("jdbc") == 1
        assert sorted(logged) == ([100, 100] if fallback else [100, 100, 200])
        # Scalar/row-aligned programs deliberately retain warm generations;
        # release this test's data with the existing fixture cleanup owner.
        await _retire_generations()
        assert await _live_generation_count() == 0


@pytest.mark.parametrize("abandon", [False, True], ids=["accepted-parent", "staging-fallback"])
async def test_split_pocket_credit_requires_an_accepted_parent(abandon, monkeypatch):
    """Bug-12549/12361: physical pocket reads persist, but abandoned credit does not."""
    from shared.config import bootstrap
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.routing import pocket_matcher

    inner_sql = "SELECT SUM(value) AS total FROM phase3orders WHERE region = 'EMEA'"
    outer_sql = f"SELECT total FROM ({inner_sql}) AS child"
    principal = _ADMIN_PRINCIPAL

    monkeypatch.setitem(bootstrap._SNAPSHOT, "pocket.enabled", True)

    async def enabled_setting(*_args, **_kwargs):
        return True

    monkeypatch.setattr(pocket_matcher, "get_setting", enabled_setting)
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(
            factory, schema, operator="add", operand_count=1,
            root_rows=[
                {"r": "EMEA", "v": Decimal("8.00")},
                {"r": "EMEA", "v": Decimal("4.00")},
                {"r": "APAC", "v": Decimal("100.00")},
            ],
        )
        pocket_id = await _install_root_test_pocket(
            factory, schema, ids,
            parse_sql_to_ir(inner_sql, str(ids.root_model)).query_fingerprint,
        )
        await routes._evict_model_caches(str(ids.root_model))

        execute = routes.execute_routed_query

        async def observed_physical_usage(bound, decision, db):
            if decision.route_type == "source":
                # Keep one same-query measured source baseline well above the
                # pocket read without making the saved-time assertion flaky.
                await asyncio.sleep(0.05)
            rows, _bytes, columns, endpoint = await execute(bound, decision, db)
            return rows, 100, columns, endpoint

        monkeypatch.setattr(qr_routed_execution, "execute_routed_query", observed_physical_usage)
        baseline_response = await _execute(
            factory, ids, principal=principal,
            request=routes.ExecuteRequest(
                model_id=str(ids.root_model), protocol="jdbc",
                force_route="source", raw_query=inner_sql,
            ),
        )
        assert baseline_response.rows == [{"total": Decimal("12.00")}]

        if abandon:
            from src.composition import complex_sql_split

            monkeypatch.setattr(complex_sql_split, "staging_columns", lambda *_args, **_kwargs: None)

        response = await _execute(
            factory, ids, principal=principal,
            request=routes.ExecuteRequest(
                model_id=str(ids.root_model), protocol="jdbc", raw_query=outer_sql,
            ),
        )
        assert response.rows == [{"total": Decimal("12.00")}]
        assert response.route_type == ("source" if abandon else "composite")

        from shared.query_log_client_kinds import INTERNAL_SPLIT_PROTOCOL

        async with factory() as db:
            pocket = await db.get(PocketDefinition, pocket_id)
            logs = list((await db.execute(
                select(QueryLog).where(QueryLog.model_id == ids.root_model)
            )).scalars())
        split_logs = [log for log in logs if log.protocol == INTERNAL_SPLIT_PROTOCOL]
        child = next((log for log in split_logs if log.pocket_id == pocket_id), None)
        if child is None:
            split_details = []
            async with factory() as db:
                for log in split_logs:
                    details = list((await db.execute(
                        select(RouteLog.route_stage, RouteLog.detail)
                        .where(RouteLog.query_log_id == log.id)
                    )).all())
                    split_details.append((log.raw_query, log.route_type, details))
            pytest.fail(f"split child did not serve the pocket: {split_details}")
        baseline = next(
            log for log in logs
            if log.raw_query == inner_sql and log.route_type == "source"
        )
        assert child.bytes_processed == 100
        expected_saved = max(baseline.execution_ms - child.execution_ms, 0)
        assert pocket.hit_count == (0 if abandon else 1)
        assert pocket.time_saved_ms_total == (0 if abandon else expected_saved)

        if abandon:
            # A discarded split must not leave request-local staging active in
            # this worker. A later ordinary pocket read still receives credit.
            follow_up = await _execute(
                factory, ids, principal=principal,
                request=routes.ExecuteRequest(
                    model_id=str(ids.root_model), protocol="jdbc", raw_query=inner_sql,
                ),
            )
            assert follow_up.rows == [{"total": Decimal("12.00")}]
            assert follow_up.route_type == "pocket"
            async with factory() as db:
                pocket = await db.get(PocketDefinition, pocket_id)
            assert pocket.hit_count == 1


@pytest.mark.parametrize("operation", [
    "equality", "in", "join", "group", "distinct", "union", "intersect", "except",
    "simple_case", "nullif",
])
async def test_collation_sensitive_outer_operations_keep_case_insensitive_source_answers(operation, monkeypatch):
    """Bug-11772: equality and duplicate elimination use the source's collation."""
    from src.composition import complex_sql_split

    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", root_rows=[
            {"r": "UK", "v": 10}, {"r": "uk", "v": 20}, {"r": "ÉU", "v": 5},
        ])
        async with factory() as db:
            await db.execute(text(
                f'CREATE COLLATION IF NOT EXISTS "{schema}".case_insensitive '
                "(provider = icu, locale = 'und-u-ks-level2', deterministic = false)"
            ))
            await db.execute(text(
                f'ALTER TABLE "{schema}".phase3_orders_fact '
                f'ALTER COLUMN region TYPE TEXT COLLATE "{schema}".case_insensitive'
            ))
            await db.commit()
        left = "SELECT region, SUM(value) AS s FROM phase3orders WHERE ASCII(region) = 85 GROUP BY region"
        right = "SELECT region, SUM(value) AS s FROM phase3orders WHERE ASCII(region) = 117 GROUP BY region"
        both = f"({left}) UNION ALL ({right})"
        queries = {
            "simple_case": (f"SELECT SUM(CASE region WHEN 'uk' THEN s ELSE 0 END) AS n FROM ({left}) t", 10),
            "nullif": (f"SELECT COUNT(NULLIF(region, 'uk')) AS n FROM ({left}) t", 0),
            "equality": (f"SELECT SUM(s) AS n FROM ({left}) t WHERE region = 'uk'", 10),
            "in": (f"SELECT SUM(s) AS n FROM ({left}) t WHERE region IN ('uk', 'éu')", 10),
            "join": (f"SELECT COUNT(*) AS n FROM ({left}) a JOIN ({right}) b ON a.region = b.region", 1),
            "group": (f"SELECT COUNT(*) AS n FROM (SELECT region FROM ({both}) t GROUP BY region) g", 1),
            "distinct": (f"SELECT COUNT(*) AS n FROM (SELECT DISTINCT region FROM ({both}) t) d", 1),
            "union": (f"SELECT COUNT(*) AS n FROM (SELECT region FROM ({left}) a UNION SELECT region FROM ({right}) b) u", 1),
            "intersect": (f"SELECT COUNT(*) AS n FROM (SELECT region FROM ({left}) a INTERSECT SELECT region FROM ({right}) b) u", 1),
            "except": (f"SELECT COUNT(*) AS n FROM (SELECT region FROM ({left}) a EXCEPT SELECT region FROM ({right}) b) u", 0),
        }
        sql, expected = queries[operation]
        request = routes.ExecuteRequest(model_id=str(ids.root_model), protocol="jdbc", raw_query=sql)
        candidate = await _execute(factory, ids, principal=None, request=request)
        monkeypatch.setattr(complex_sql_split, "answer_in_parts", AsyncMock(return_value=None))
        whole = await _execute(factory, ids, principal=None, request=request)
        assert candidate.rows == whole.rows == [{"n": expected}]
        assert candidate.route_type == whole.route_type == "source"
        assert await _live_generation_count() == 0


async def test_source_identity_is_preserved_when_two_connections_share_physical_names():
    """Bug-11847: an unselected table on another connection is not a query source."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", root_rows=[
            {"r": "UK", "v": 10}, {"r": "US", "v": 20},
        ])
        connection, source, table = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        async with factory() as db:
            db.add(ProjectConnection(
                id=connection, project_id=ids.project, display_name="other connection",
                connection_type="postgresql", encrypted_credentials=_source_credentials(),
                config={"schema": schema},
            ))
            await db.flush()
            db.add(DataSource(
                id=source, model_id=ids.root_model, project_connection_id=connection,
                source_type="postgresql", display_name="unrelated source", default_schema=schema,
                config={},
            ))
            await db.flush()
            db.add(ModelTable(
                id=table, model_id=ids.root_model, source_id=source, table_type="dimension",
                physical_name=f"{schema}.phase3_orders_fact", alias="unrelated", display_name="Unrelated",
            ))
            await db.flush()
            version = await db.get(ModelVersion, ids.root_version)
            version.snapshot_json = await snapshot_model(ids.root_model, db)
            await db.commit()
        invalidate(ids.root_model)
        reset_request_pins()
        response = await _execute(factory, ids, principal=None, request=routes.ExecuteRequest(
            model_id=str(ids.root_model), protocol="jdbc", raw_query=(
                "SELECT region, value FROM (SELECT region, value FROM phase3orders) t ORDER BY value"
            ),
        ))
        assert response.route_type == "source"
        assert response.rows == [{"region": "UK", "value": 10}, {"region": "US", "value": 20}]
        assert await _live_generation_count() == 0


async def test_bug11772_an_outer_step_that_orders_text_answers_at_the_source():
    """The working area could order text differently from the source, so a
    statement whose outer step orders text is answered at the source as one
    statement (constitution 1.17, 1.18), and nothing is staged."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", root_rows=[
            {"r": "UK", "v": 10}, {"r": "US", "v": 30},
        ])
        response = await _execute(factory, ids, principal=None, request=routes.ExecuteRequest(
            model_id=str(ids.root_model), protocol="jdbc",
            raw_query=(
                "WITH t AS (SELECT region, SUM(value) AS total FROM phase3orders GROUP BY region) "
                "SELECT region, total FROM t ORDER BY region"
            ),
        ))
        assert response.route_type == "source"
        assert response.rows == [{"region": "UK", "total": 10}, {"region": "US", "total": 30}]
        assert await _live_generation_count() == 0


async def test_bug11575_a_part_larger_than_its_share_answers_at_the_source(monkeypatch):
    """Bug-12482: ordered UNION output aliases bind before source fallback.

    A part that does not fit its working-table share is not staged: the
    statement is answered at the source as one statement, with the same
    numbers, and nothing is left in the working area.
    """
    from src.composition import complex_sql_split

    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", root_rows=[
            {"r": "UK", "v": 10}, {"r": "US", "v": 30},
        ])
        monkeypatch.setattr(
            complex_sql_split, "request_operand_share", lambda _limits, _count: (1_000_000, 1),
        )
        response = await _execute(factory, ids, principal=None, request=routes.ExecuteRequest(
            model_id=str(ids.root_model), protocol="jdbc",
            raw_query=(
                "SELECT region, total FROM (SELECT region, SUM(value) AS total "
                "FROM phase3orders GROUP BY region) t UNION ALL "
                "SELECT 'ALL' AS region, SUM(value) AS total FROM phase3orders ORDER BY region"
            ),
        ))
        assert response.route_type == "source"
        assert response.rows == [
            {"region": "ALL", "total": 40},
            {"region": "UK", "total": 10},
            {"region": "US", "total": 30},
        ]
        assert await _live_generation_count() == 0


async def test_wide_part_stops_staging_and_answers_at_the_source(monkeypatch):
    """Bug-11848: actual bounded source read, HTTP mapping, context reset and fallback."""
    from src.composition import row_aligned_runtime
    from src.execution.dispatcher import effective_max_bytes

    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", root_rows=[{"r": "x" * 1500, "v": 10}])
        admit = row_aligned_runtime.assert_workarea_admits_cold_operands

        async def admit_small(*args, **kwargs):
            await admit(*args, **kwargs)
            return 200

        execute = routes._handle_execute
        limits_seen = []
        part = "SELECT region, SUM(value) AS s FROM phase3orders GROUP BY region"

        async def observe(body, *args, **kwargs):
            if body.raw_query == part:
                limits_seen.append(effective_max_bytes())
            return await execute(body, *args, **kwargs)

        monkeypatch.setattr(row_aligned_runtime, "assert_workarea_admits_cold_operands", admit_small)
        monkeypatch.setattr(qr_query_execution, "_handle_execute", observe)
        response = await _execute(factory, ids, principal=None, request=routes.ExecuteRequest(
            model_id=str(ids.root_model), protocol="jdbc",
            raw_query=f"WITH a AS ({part}) SELECT a.s + b.s AS total FROM a CROSS JOIN a b",
        ))
        assert response.route_type == "source"
        assert response.rows == [{"total": 20}]
        assert limits_seen == [200]
        assert effective_max_bytes() > 200
        assert await _live_generation_count() == 0


@pytest.mark.parametrize("sql", [
    "WITH q AS (SELECT 1 AS region) SELECT region AS exposed FROM phase3orders",
    "SELECT (SELECT region FROM (SELECT 1 AS region) AS q(x)) AS exposed FROM phase3orders",
    "WITH unused AS (SELECT 1 AS region) SELECT (SELECT region FROM (SELECT 1 AS n) q) AS exposed FROM phase3orders",
    "WITH q AS (SELECT 1 AS region) SELECT (SELECT region FROM q AS r(x)) AS exposed FROM phase3orders",
    "SELECT (SELECT region FROM (SELECT * FROM (SELECT 1 AS region) t) q(x)) AS exposed FROM phase3orders",
    "SELECT (SELECT region FROM (SELECT 1 AS n, t.* FROM (SELECT 2 AS region) t) q(x, y)) AS exposed FROM phase3orders",
    "SELECT (SELECT region FROM (SELECT t.*, 2 AS region FROM (SELECT 1 AS n) t) q(x, y)) AS exposed FROM phase3orders",
    "WITH q AS (SELECT 1 AS region) SELECT (SELECT (SELECT region) FROM q r(x)) AS exposed FROM phase3orders",
])
async def test_bug12758_12759_hidden_correlated_reads_refuse_before_source(sql, monkeypatch):
    """Unused CTEs and replaced outputs never authorize a hidden model read."""
    from shared import source_executor
    from src.execution import dispatcher
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", root_rows=[{"r": "UK", "v": 10}])
        technical = uuid.uuid4()
        async with factory() as db:
            await db.execute(delete(RowSecurityRule).where(RowSecurityRule.model_id == ids.root_model))
            column = await db.get(ModelColumn, ids.root_region)
            column.is_hidden, column.hidden_reason = True, "manual"
            db.add(Persona(id=technical, model_id=ids.root_model, name="Technical", slug="technical",
                           is_builtin_technical=True, includes_hidden_columns=True))
            version = await db.get(ModelVersion, ids.root_version)
            version.snapshot_json = await snapshot_model(ids.root_model, db)
            await db.commit()
        invalidate(ids.root_model)
        source = AsyncMock(side_effect=AssertionError("A refused read must not execute"))
        with monkeypatch.context() as scoped:
            scoped.setattr(source_executor, "execute_source_sql", source)
            scoped.setattr(source_executor, "execute_routed_query", source)
            scoped.setattr(dispatcher, "execute_routed_query", source)
            with pytest.raises(HTTPException) as failure:
                await _execute(factory, ids, principal=None, request=routes.ExecuteRequest(
                    model_id=str(ids.root_model), protocol="jdbc", raw_query=sql))
            assert failure.value.status_code in (403, 422)
            assert "region" not in str(failure.value.detail).lower()
            source.assert_not_awaited()
        answer = await _execute_as_persona(factory, ids, technical, sql)
        assert answer.rows == [{"exposed": "UK"}]


@pytest.mark.parametrize("sql,expected", [
    ("SELECT q.x AS exposed FROM (SELECT 1 AS region) AS q(x)", 1),
    ("SELECT q.region AS exposed FROM (SELECT 1 AS replaced, 2 AS region) AS q(x)", 2),
    ("WITH q(x) AS (SELECT 1 AS replaced, 2 AS region) SELECT q.region AS exposed FROM q", 2),
    ("WITH q AS (SELECT 1 AS region) SELECT r.x AS exposed FROM q AS r(x)", 1),
    ("WITH q(a, region) AS (SELECT 1 AS first, 2 AS second) SELECT r.region AS exposed FROM q AS r(x)", 2),
    ("WITH q AS (SELECT 1 AS region) SELECT a.x + b.y AS exposed FROM q a(x) CROSS JOIN q b(y)", 2),
    ("SELECT q.x AS exposed FROM (SELECT * FROM (SELECT 1 AS region) t) q(x)", 1),
    ("SELECT q.region AS exposed FROM (SELECT * FROM (SELECT 1 AS replaced, 2 AS region) t) q(x)", 2),
    ("SELECT q.y AS exposed FROM (SELECT 1 AS n, t.* FROM (SELECT 2 AS region) t) q(x, y)", 2),
    ("SELECT q.region AS exposed FROM (SELECT t.*, 2 AS region FROM (SELECT 1 AS n) t) q(x)", 2),
    ("SELECT q.y AS exposed FROM (SELECT t.*, 2 AS region FROM (SELECT 1 AS n) t) q(x, y)", 2),
    ("WITH q AS (SELECT 1 AS region) SELECT (SELECT r.x) AS exposed FROM q r(x)", 1),
    ("SELECT q.local_value AS exposed FROM (SELECT 1 AS local_value, ROW_NUMBER() OVER ()) q", 1),
    ("SELECT q.local_value AS exposed FROM (SELECT 1 AS local_value, 2 AS sibling, 3 AS sibling) q", 1),
    ("SELECT q.x AS exposed FROM (SELECT ROW_NUMBER() OVER (), 1 AS local_value) q(ignored, x)", 1),
])
async def test_bug12759_positional_aliases_keep_only_unrenamed_trailing_outputs(sql, expected):
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add")
        # Keep one governed model read so the ordinary production path executes.
        query = f"SELECT ({sql}) AS exposed FROM phase3orders LIMIT 1"
        answer = await _execute(factory, ids, principal=None, request=routes.ExecuteRequest(
            model_id=str(ids.root_model), protocol="jdbc", raw_query=query))
        assert answer.rows == [{"exposed": expected}]


@pytest.mark.parametrize("cte", [False, True])
async def test_bug12760_derived_grouping_alias_returns_grouped_counts(cte):
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add", root_rows=[
            {"r": "UK", "v": 10}, {"r": "UK", "v": 20}, {"r": "US", "v": 30}])
        async with factory() as db:
            await db.execute(delete(RowSecurityRule).where(RowSecurityRule.model_id == ids.root_model))
            await db.commit()
        sql = ("WITH q AS (SELECT region FROM phase3orders) SELECT region AS label, COUNT(*) AS n FROM q GROUP BY label"
               if cte else "SELECT region AS label, COUNT(*) AS n FROM (SELECT region FROM phase3orders) q GROUP BY label")
        answer = await _execute(factory, ids, principal=None, request=routes.ExecuteRequest(
            model_id=str(ids.root_model), protocol="jdbc", raw_query=sql))
        assert sorted(answer.rows, key=lambda row: row["label"]) == [{"label": "UK", "n": 2}, {"label": "US", "n": 1}]
        # Input-column precedence: label aliases a constant but region is input.
        precedence = sql.replace("region AS label", "'constant' AS region").replace("GROUP BY label", "GROUP BY region")
        answer = await _execute(factory, ids, principal=None, request=routes.ExecuteRequest(
            model_id=str(ids.root_model), protocol="jdbc", raw_query=precedence))
        assert sorted(row["n"] for row in answer.rows) == [1, 2]
        # A physical name absent from this derived input can still be a
        # legal grouping output alias; the whole model is not its namespace.
        local_alias = ("WITH q AS (SELECT value FROM phase3orders) SELECT 1 AS region, COUNT(*) AS n FROM q GROUP BY region"
                       if cte else "SELECT 1 AS region, COUNT(*) AS n FROM (SELECT value FROM phase3orders) q GROUP BY region")
        answer = await _execute(factory, ids, principal=None, request=routes.ExecuteRequest(
            model_id=str(ids.root_model), protocol="jdbc", raw_query=local_alias))
        assert answer.rows == [{"region": 1, "n": 3}]
        for invalid in (sql.replace("GROUP BY label", "GROUP BY missing"),
                        sql.replace("GROUP BY label", "GROUP BY q.label")):
            with pytest.raises(HTTPException):
                await _execute(factory, ids, principal=None, request=routes.ExecuteRequest(
                    model_id=str(ids.root_model), protocol="jdbc", raw_query=invalid))


@pytest.mark.parametrize("reason", ["join", "manual"])
async def test_bug12761_default_date_binding_and_ytd_preserve_hidden_key_semantics(reason):
    """The owner's explicit date bind, rather than its catalogue, grants use."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add")
        await _add_monthly_comparisons(factory, schema, ids, "packed", [(2026, 1), (2026, 2)])
        async with factory() as db:
            await db.execute(delete(RowSecurityRule).where(RowSecurityRule.model_id == ids.root_model))
            base = await db.get(Measure, ids.root_measure)
            column = await db.get(ModelColumn, base.date_dimension_column_id)
            column.is_hidden, column.hidden_reason = True, reason
            version = await db.get(ModelVersion, ids.root_version)
            version.snapshot_json = await snapshot_model(ids.root_model, db)
            await db.commit()
        invalidate(ids.root_model)
        query = routes.ExecuteRequest(model_id=str(ids.root_model), protocol="jdbc",
                                      raw_query="SELECT observed_date FROM phase3orders")
        if reason == "manual":
            with pytest.raises(HTTPException) as failure:
                await _execute(factory, ids, principal=None, request=query)
            assert failure.value.status_code in (403, 422)
        else:
            answer = await _execute(factory, ids, principal=None, request=query)
            assert len(answer.rows) == 2
            ytd = await _execute(factory, ids, principal=None, request=routes.ExecuteRequest(
                model_id=str(ids.root_model), protocol="jdbc",
                raw_query="SELECT year,period,ytd_value FROM phase3orders WHERE year=2026 AND period=202602 GROUP BY year,period"))
            assert ytd.rows == [{"year": 2026, "period": 202602, "ytd_value": 300}], ytd.routed_sql


async def test_operand_binding_read_failure_preserves_next_operand_and_caller_write(monkeypatch):
    """Bug-12253: a real aborted read must not poison B or roll back caller state."""
    from shared import artifact_target_binding
    from src.composition.row_aligned_runtime import capture_operand_source_bindings

    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add")
        operands = [SimpleNamespace(model_id=str(model_id), non_conformed=False,
            decision=SimpleNamespace(reason="source", source_binding=None, model_data_epoch=None))
            for model_id in (ids.root_model, ids.other_model)]
        real_binding = artifact_target_binding.current_source_build_binding
        async def read_binding(db, model_id):
            if str(model_id) == str(ids.root_model):
                await db.execute(text("SELECT missing_operand_binding_metadata"))
            return await real_binding(db, model_id)
        monkeypatch.setattr(artifact_target_binding, "current_source_build_binding", read_binding)
        async with factory() as db:
            caller_model = await db.get(Model, ids.root_model)
            caller_model.data_epoch = 77
            await db.flush()
            expected_other_epoch = (await db.execute(select(Model.data_epoch).where(
                Model.id == ids.other_model))).scalar_one()
            await capture_operand_source_bindings(db, operands)
            assert operands[0].decision.source_binding is None
            assert operands[0].decision.model_data_epoch is None
            assert operands[1].decision.source_binding is not None
            assert operands[1].decision.source_binding.routing_fingerprint
            assert operands[1].decision.model_data_epoch == expected_other_epoch
            assert (await db.execute(select(Model.data_epoch).where(Model.id == ids.root_model))).scalar_one() == 77
            await db.commit()
        async with factory() as db:
            assert (await db.get(Model, ids.root_model)).data_epoch == 77


async def test_grouped_raw_measure_and_aggregate_keep_distinct_inputs_and_outputs():
    """Bug-11367/Bug-11366: a raw grouped input is not the aggregate's input."""
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed(factory, schema, operator="add")
        column_id = uuid.uuid4()
        async with factory() as db:
            await db.execute(text(f'ALTER TABLE "{schema}".phase3_orders_fact ADD COLUMN fee numeric'))
            await db.execute(text(f'UPDATE "{schema}".phase3_orders_fact SET fee=CASE WHEN value>10 THEN 7 ELSE 2 END'))
            db.add(ModelColumn(id=column_id, model_table_id=ids.root_table, column_name="fee", data_type="numeric"))
            await db.flush()
            db.add(Measure(id=uuid.uuid4(), model_id=ids.root_model, name="fee", source_column_id=column_id, measure_type="standard", data_type="numeric", default_agg="sum"))
            await db.flush()
            version = await db.get(ModelVersion, ids.root_version)
            version.snapshot_json = await snapshot_model(ids.root_model, db)
            expected = [dict(row) for row in (await db.execute(text(f'SELECT value AS a, fee-SUM(value) AS x FROM "{schema}".phase3_orders_fact GROUP BY value,fee ORDER BY a'))).mappings()]
            await db.commit()
        invalidate(ids.root_model)
        response = await _execute(factory, ids, principal=None, request=routes.ExecuteRequest(model_id=str(ids.root_model), protocol="jdbc", raw_query="SELECT value AS a, fee-SUM(value) AS x FROM phase3orders GROUP BY value,fee ORDER BY a"))
        assert response.columns == ["a", "x"]
        assert response.rows == expected
        async with factory() as db:
            column = await db.get(ModelColumn, column_id)
            column.is_hidden = True
            await db.flush()
            version = await db.get(ModelVersion, ids.root_version)
            version.snapshot_json = await snapshot_model(ids.root_model, db)
            await db.commit()
        invalidate(ids.root_model)
        with pytest.raises(HTTPException) as refused:
            await _execute(factory, ids, principal=None, request=routes.ExecuteRequest(model_id=str(ids.root_model), protocol="jdbc", raw_query="SELECT value AS a, fee-SUM(value) AS x FROM phase3orders GROUP BY value,fee ORDER BY a"))
        assert refused.value.status_code == 422
        assert refused.value.detail["sqlstate"] == "42703"
        assert "fee" not in refused.value.detail["message"]


