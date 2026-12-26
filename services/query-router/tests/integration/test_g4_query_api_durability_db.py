"""G4/B03 real query API proof for read-only explain and refusal durability.

The route-level unit tests can prove that a flag is passed to a mocked router,
but not that ``/explain`` leaves a persisted pocket untouched or that a real
``/execute`` refusal commits the population observation and failure log.  This
probe drives both API handlers with a real tenant session and a real matcher,
RLS compiler, persistence boundary, and close/reopen read.

Test escape: the previous guard mocked the matcher and asserted calls, so it
could not catch an accidental explain commit or an execute refusal that rolled
back its durable observation.  Guard: the RLS rule id, exact pocket state, and
QueryLog assertions after new-session rereads.  Tier: T3.
"""
from __future__ import annotations

import asyncio
import os
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import unquote, urlparse

import httpx
import pytest

from shared.tests.real_pg import registered_tenant_authority
from fastapi import HTTPException
from sqlalchemy import event, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from conftest import attach_fixture_deployed_shape

from shared.auth.middleware import CurrentUser
from shared.config import bootstrap
from shared.db.models import (
    DataSource,
    DataTarget,
    Dimension,
    Join,
    Measure,
    Model,
    ModelVersion,
    ModelSetting,
    ModelColumn,
    ModelTable,
    PocketDefinition,
    PocketPredicate,
    PocketRefreshRun,
    Project,
    ProjectConnection,
    QueryLog,
    RowSecurityRule,
)
from shared.security.credential_crypto import encrypt_json
from shared.model_snapshot.serialiser import snapshot_model

from src.ir.logical_query import BoundQuery, LogicalFilter, LogicalQuery
from src.parsing.sql_parser import parse_sql_to_ir
from src.routing import pocket_matcher


pytestmark = pytest.mark.integration

_DB_URL = os.environ.get("TESSALLITE_VERSIONING_DB_URL") or os.environ.get(
    "TESSALLITE_IMPORTER_REHYDRATION_DB_URL"
)
_JOIN_QUERY_SQL = (
    "SELECT region, SUM(amount) FROM g4b03model "
    "WHERE amount > 0 GROUP BY region"
)


@asynccontextmanager
async def _isolated_schema(pool):
    if not _DB_URL:
        pytest.skip("no versioning/importer Postgres URL configured")
    async with pool.schema(_DB_URL) as schema:
        source_schema = f"{schema}_source"
        target_schema = f"{schema}_pockets"
        engine = create_async_engine(_DB_URL, future=True)

        @event.listens_for(engine.sync_engine, "checkout")
        def _set_search_path(dbapi_connection, _record, _proxy):  # noqa: ANN001
            cursor = dbapi_connection.cursor()
            cursor.execute(f'SET search_path TO "{schema}"')
            cursor.close()

        factory = async_sessionmaker(
            engine, expire_on_commit=False, info={"tenant_id": _user().tenant_id},
        )
        try:
            async with engine.begin() as conn:
                await conn.exec_driver_sql(f'CREATE SCHEMA "{source_schema}"')
                await conn.exec_driver_sql(f'CREATE SCHEMA "{target_schema}"')
            with pytest.MonkeyPatch.context() as authority:
                async with registered_tenant_authority(_DB_URL, authority, tenant_id=_user().tenant_id):
                    yield factory, source_schema, target_schema
        finally:
            from shared import source_pool
            await source_pool.close_all_pools()
            source_pool.reset_pool_manager_state()
            async with engine.begin() as conn:
                await conn.exec_driver_sql(
                    f'DROP SCHEMA IF EXISTS "{source_schema}" CASCADE'
                )
                await conn.exec_driver_sql(
                    f'DROP SCHEMA IF EXISTS "{target_schema}" CASCADE'
                )
            await engine.dispose()


def _user() -> CurrentUser:
    return CurrentUser(
        user_id="g4-b03-user", tenant_id="g4-b03-tenant",
        email="g4-b03-user@example.test", role="tenant_admin",
        roles=["tenant_admin"], raw_token="g4-b03-token",
    )


async def _seed(factory, source_schema, target_schema, *, deployed=False):
    ids = SimpleNamespace(
        project=uuid.uuid4(), model=uuid.uuid4(), connection=uuid.uuid4(),
        source=uuid.uuid4(), target=uuid.uuid4(), fact=uuid.uuid4(),
        dim=uuid.uuid4(), amount=uuid.uuid4(), region_key=uuid.uuid4(),
        region=uuid.uuid4(), security_dimension=uuid.uuid4(),
        region_dimension=uuid.uuid4(), measure=uuid.uuid4(),
        join=uuid.uuid4(), pocket=uuid.uuid4(), refresh_run=uuid.uuid4(),
        rls_rule=uuid.uuid4(), version=uuid.uuid4(), next_version=uuid.uuid4(),
    )
    parsed = urlparse(_DB_URL.replace("postgresql+asyncpg://", "postgresql://"))
    async with factory() as db:
        db.add(Project(
            id=ids.project, slug="g4b03-project", display_name="G4 B03",
        ))
        credentials = encrypt_json({
            "user": unquote(parsed.username or ""),
            "password": unquote(parsed.password or ""),
        })
        connection_config = {
            "host": parsed.hostname, "port": parsed.port or 5432,
            "database": parsed.path.lstrip("/"),
        }
        db.add(ProjectConnection(
            id=ids.connection, project_id=ids.project,
            display_name="source-and-pocket-target", connection_type="postgresql",
            encrypted_credentials=credentials,
            config={**connection_config, "schema": source_schema},
        ))
        model = Model(
            id=ids.model, project_id=ids.project, slug="g4b03model",
            display_name="G4 B03 model", seed="g4b03seed", deploy_epoch=4,
        )
        db.add(model)
        db.add(DataSource(
            id=ids.source, model_id=ids.model,
            project_connection_id=ids.connection, source_type="postgresql",
            display_name="source", default_schema=source_schema, config={},
        ))
        db.add(DataTarget(
            id=ids.target, model_id=ids.model,
            project_connection_id=ids.connection, target_type="postgresql",
            display_name="target", config={"schema": target_schema},
        ))
        await db.flush()
        model.target_id = ids.target
        db.add_all([
            ModelTable(
                id=ids.fact, model_id=ids.model, source_id=ids.source,
                table_type="fact", physical_name="fact_sales", alias="fact",
                display_name="Fact",
            ),
            ModelTable(
                id=ids.dim, model_id=ids.model, source_id=ids.source,
                table_type="dim_detail", physical_name="dim_region", alias="region",
                display_name="Region",
            ),
        ])
        await db.flush()
        db.add_all([
            ModelColumn(
                id=ids.amount, model_table_id=ids.fact,
                column_name="amount", data_type="numeric", is_nullable=False,
            ),
            ModelColumn(
                id=ids.region_key, model_table_id=ids.fact,
                column_name="region_key", data_type="text", is_nullable=False,
            ),
            ModelColumn(
                id=ids.region, model_table_id=ids.dim,
                column_name="region", data_type="text", is_nullable=False,
                is_primary_key=True,
            ),
        ])
        await db.flush()
        db.add(Dimension(
            id=ids.security_dimension, model_id=ids.model, name="region_key",
            source_column_id=ids.region_key,
        ))
        db.add(Dimension(
            id=ids.region_dimension, model_id=ids.model, name="region",
            source_column_id=ids.region,
        ))
        db.add(Measure(
            id=ids.measure, model_id=ids.model, name="amount",
            source_column_id=ids.amount, measure_type="standard",
            data_type="numeric", default_agg="sum", is_additive=True,
        ))
        db.add_all([
            Join(
                id=ids.join, model_id=ids.model,
                left_table_id=ids.fact, right_table_id=ids.dim,
                join_type="left", cardinality="many_to_one",
                left_column_id=ids.region_key, right_column_id=ids.region,
                population_participation="preserve_base_rows",
                population_participation_source="manual",
            ),
            RowSecurityRule(
                id=ids.rls_rule, model_id=ids.model, name="g4-b03-region",
                dimension_path="fact.region_key", rule_type="role_predicate",
                predicate_expression=(
                    "dimension_in('fact.region_key', 'EMEA', 'GHOST')"
                ),
                applies_to_roles=["tenant_admin"], is_enabled=True,
            ),
        ])
        await db.flush()
        if deployed:
            version_snapshot = await snapshot_model(ids.model, db)
            db.add(ModelVersion(
                id=ids.version, model_id=ids.model, version_number=1,
                snapshot_json=version_snapshot,
                created_by="g4-b03-test",
            ))
            await db.flush()
            model = await db.get(Model, ids.model)
            model.deployed_version_id = ids.version
            await db.flush()

        await db.execute(text(
            f'CREATE TABLE "{source_schema}"."fact_sales" '
            "(amount integer, region_key text)"
        ))
        await db.execute(text(
            f'CREATE TABLE "{source_schema}"."dim_region" (region text PRIMARY KEY)'
        ))
        await db.execute(text(
            f'INSERT INTO "{source_schema}"."fact_sales" '
            "(amount, region_key) VALUES (10, 'EMEA'), (20, 'EMEA'), "
            "(5, 'GHOST'), (99, 'APAC')"
        ))
        await db.execute(text(
            f'INSERT INTO "{source_schema}"."dim_region" (region) '
            "VALUES ('EMEA'), ('APAC')"
        ))
        db.add(PocketDefinition(
            id=ids.pocket, model_id=ids.model, target_id=ids.target,
            physical_table_name="slice_a", target_schema=target_schema,
            defining_sql="SELECT * FROM g4b03model WHERE amount > 0",
            query_fingerprint="g4b03-fingerprint",
            predicate_set_hash="g4b03-predicates", status="fresh",
            built_for_version_id=ids.version if deployed else None,
            built_for_epoch=4 if deployed else None,
            population_eligibility="unknown", row_count=4, storage_bytes=400,
            last_refresh_at=datetime.now(timezone.utc),
        ))
        await db.flush()
        # Bug-11087: every pocket has a governing WHERE; the query below
        # narrows into it.
        db.add(PocketPredicate(
            pocket_definition_id=ids.pocket, column_name="amount",
            operator="gt", value_json={"value": 0},
        ))
        db.add(PocketRefreshRun(
            id=ids.refresh_run, pocket_definition_id=ids.pocket,
            refresh_mode="full", status="completed", triggered_by="g4-b03",
            completed_at=datetime.now(timezone.utc), rows_written=4,
        ))
        await db.flush()
        pocket = await db.get(PocketDefinition, ids.pocket)
        # The matcher checks the built pocket table before serving it (P4.1
        # physical pre-select); a pocket whose table does not exist is not
        # served. Build the table the manifest records.
        await db.execute(text(
            f'CREATE TABLE "{target_schema}"."slice_a" '
            "(region_key text, region text, amount integer)"
        ))
        await db.execute(text(
            f'INSERT INTO "{target_schema}"."slice_a" '
            "(region_key, region, amount) VALUES "
            "('EMEA', 'EMEA', 10), ('EMEA', 'EMEA', 20), "
            "('GHOST', NULL, 5), ('APAC', 'APAC', 99)"
        ))
        await db.commit()
        # Capture actual source/target identities and exposed physical columns
        # through the same manifest writer as a completed pocket build.
        from shared.artifact_target_binding import resolve_source_binding_dict
        from shared.pocket.row_manifest import write_pocket_row_manifest
        connection = await db.get(ProjectConnection, ids.connection)
        target = await db.get(DataTarget, ids.target)
        source_binding = await resolve_source_binding_dict(
            ids.model, connection, tenant_session=db, system_session=db,
        )
        assert await write_pocket_row_manifest(
            pocket=pocket, run_id=ids.refresh_run, target=target,
            target_conn=connection, target_schema=target_schema,
            target_table="slice_a", tenant_session=db, system_session=db,
            source_binding_dict=source_binding,
        )
        await db.commit()
    return ids


def _bound(
    model, column_id, region_key_id=None, measure_id=None, region_dimension=None,
) -> BoundQuery:
    measure = SimpleNamespace(
        id=measure_id or uuid.uuid5(column_id, "g4b03-amount"),
        name="amount", source_column_id=column_id,
        default_agg="sum", is_additive=True, measure_type="standard",
        expression=None, calc_agg_mode=None, semi_additive_behavior=None,
        variant_kind=None,
    )
    governing = LogicalFilter("amount", "gt", 0)
    logical = LogicalQuery(
        model_id=str(model.id), protocol="jdbc",
        raw_query=_JOIN_QUERY_SQL,
        requested_measures=["amount"], requested_dimensions=["region"],
        filters=[governing], grain=["region"], order_by=[], limit=None, offset=None,
        query_fingerprint="g4b03-fingerprint",
        # Bug-10626: whether the query aggregates the measure is read from
        # the parser's SELECT items.
        select_expressions=parse_sql_to_ir(_JOIN_QUERY_SQL, str(model.id)).select_expressions,
    )
    return BoundQuery(
        logical_query=logical, model=model, resolved_measures=[measure],
        resolved_dimensions=([region_dimension] if region_dimension is not None else []),
        resolved_filters=[governing],
        resolved_measures_by_name={"amount": measure},
        dim_type_by_name={"amount": "numeric", "region": "text"},
        resolved_dimensions_by_name={
            "amount": SimpleNamespace(name="amount", source_column_id=column_id),
            **({
                "region_key": SimpleNamespace(
                    name="region_key", source_column_id=region_key_id,
                ),
            } if region_key_id is not None else {}),
            **({"region": region_dimension} if region_dimension is not None else {}),
        },
    )


async def _true_setting(*_args, **_kwargs):
    return True


@pytest.mark.asyncio
@pytest.mark.real_snapshot_resolver
@pytest.mark.real_population_resolvers
@pytest.mark.parametrize("fields, invalid, sql, rows, counted", [
    ("dimensions", "region", "SELECT SUM(amount) AS total FROM g4b03model WHERE region = 'EMEA'",
     [{"total": 30}], False),
    ("dimensions", "region", "SELECT SUM(amount) AS total FROM g4b03model WHERE UPPER(region) = 'EMEA'",
     [{"total": 30}], False),
    ("dimensions", "region", "SELECT COALESCE(region_key, '') AS region_key FROM g4b03model ORDER BY region LIMIT 1",
     [{"region_key": "EMEA"}], False),
    ("dimensions", "region", "SELECT region_key FROM g4b03model GROUP BY region_key ORDER BY MAX(region) LIMIT 1",
     [{"region_key": "EMEA"}], False),
    ("measures", "amount", "SELECT region_key FROM g4b03model ORDER BY amount LIMIT 1",
     [{"region_key": "GHOST"}], False),
    ("measures", "amount", "SELECT region_key FROM g4b03model GROUP BY region_key ORDER BY SUM(amount) LIMIT 1",
     [{"region_key": "GHOST"}], False),
    ("measures", "amount",
     "SELECT amount AS value FROM g4b03model WHERE region_key = 'GHOST' ORDER BY COALESCE(region_key, '')",
     [{"value": 5}], False),
    ("dimensions", "region", "SELECT SUM(amount) AS region FROM g4b03model ORDER BY region",
     [{"region": 35}], True),
    ("dimensions", "region", "SELECT SUM(amount) AS region FROM g4b03model ORDER BY COALESCE(region, 0)",
     [{"region": 35}], True),
    ("dimensions", "region",
     "SELECT region_key, SUM(amount) AS region FROM g4b03model GROUP BY region_key ORDER BY COALESCE(region, 0) DESC LIMIT 1",
     [{"region_key": "EMEA", "region": 30}], True),
    ("dimensions", "region",
     "SELECT amount AS region FROM g4b03model ORDER BY COALESCE(region, 0) ASC LIMIT 1",
     [{"region": 5}], True),
    ("dimensions", "region",
     "SELECT amount AS region FROM g4b03model ORDER BY COALESCE(amount, 0) ASC, region ASC LIMIT 1",
     [{"region": 5}], True),
    ("dimensions", "region",
     "SELECT amount AS region FROM g4b03model ORDER BY COALESCE(g4b03model.region, 'ZZZ') ASC, amount ASC LIMIT 1",
     [{"region": 10}], False),
    ("dimensions", "region",
     "SELECT SUM(amount) AS region FROM g4b03model ORDER BY COALESCE(region, 0), MAX(g4b03model.region)",
     [{"region": 35}], False),
    ("dimensions", "region",
     "SELECT SUM(amount) AS region FROM g4b03model ORDER BY region, MAX(g4b03model.region)",
     [{"region": 35}], False),
    ("dimensions", "region",
     "SELECT region_key, MAX(amount) AS a, MIN(amount) AS b, SUM(amount) AS c FROM g4b03model GROUP BY region_key ORDER BY a / b ASC, COALESCE(c, 0) DESC LIMIT 1",
     [{"region_key": "GHOST", "a": 5, "b": 5, "c": 5}], True),
    ("dimensions", "region",
     "SELECT region_key, MAX(amount) AS a, MIN(amount) AS b, SUM(amount) AS c FROM g4b03model GROUP BY region_key ORDER BY a / b DESC, COALESCE(c, 0) ASC LIMIT 1",
     [{"region_key": "EMEA", "a": 20, "b": 10, "c": 30}], True),
    ("dimensions", "region",
     "SELECT region_key, amount AS region FROM g4b03model ORDER BY region / 10 DESC, COALESCE(region_key, '') ASC LIMIT 1",
     [{"region_key": "EMEA", "region": 20}], True),
], ids=[
    "simple-filter", "expression-filter", "dimension-sort", "dimension-expression-sort",
    "measure-sort", "expression-sort", "row-level-measure", "output-alias", "compound-output-alias",
    "grouped-compound-output-alias", "ungrouped-compound-output-alias",
    "mixed-expression-and-column-alias", "qualified-compound-input",
    "compound-alias-and-aggregate-input", "alias-and-qualified-input",
    "division-and-coalesce-sort-asc", "division-and-coalesce-sort-desc",
    "division-output-alias-and-coalesce-sort",
])
async def test_source_fallback_only_counts_demand_for_valid_inputs(
    tenant_schema_pool, fields, invalid, sql, rows, counted,
):
    from shared.db.model_write_lock_guard import model_write_lock_exempt
    from shared.db.models import AuditEvent, QueryMissLog, RouteLog
    from shared.security.predicate_compiler import Principal
    from src.api import routes
    from src.semantic.snapshot_resolver import invalidate, reset_request_pins

    async with _isolated_schema(tenant_schema_pool) as (factory, source, target):
        ids = await _seed(factory, source, target, deployed=True)
        async with factory() as db:
            # The field still resolves and its source column can answer
            # the query even though the served definition marks it invalid.
            async with model_write_lock_exempt(db, "test: seed invalid deployed field"):
                version = await db.get(ModelVersion, ids.version)
                version.snapshot_json = {
                    **version.snapshot_json,
                    fields: [
                        {**field, "is_invalid": True} if field["name"] == invalid else field
                        for field in version.snapshot_json[fields]
                    ],
                }
                await db.commit()
            invalidate(ids.model)
            reset_request_pins()
            user = _user()
            result = await routes._handle_execute(
                routes.ExecuteRequest(
                    model_id=str(ids.model), protocol="jdbc",
                    raw_query=sql,
                ),
                db, user_identity=user.email, principal=Principal.from_current_user(user),
                current_user=user, tenant_id=user.tenant_id, persona=None, persona_id=None,
            )
        async with factory() as db:
            execution = (await db.execute(select(QueryLog).where(QueryLog.model_id == ids.model))).scalar_one()
            assert result.rows == rows, execution.rewritten_query
            assert execution.route_type == "source"
            binding = (await db.execute(select(RouteLog.detail).where(
                RouteLog.query_log_id == execution.id, RouteLog.route_stage == "bind",
            ))).scalar_one()
            assert binding["counted_miss"] is counted
            assert binding["uses_invalid_objects"] is (not counted)
            if not counted:
                assert not binding.get("pocket_observation_group")
                assert not binding.get("pocket_predicate_hash")
            misses = (await db.execute(select(QueryMissLog).where(
                QueryMissLog.model_id == ids.model,
            ))).scalars().all()
            assert len(misses) == int(counted)
            assert (await db.execute(select(AuditEvent.action).where(
                AuditEvent.target_id == ids.model,
            ))).scalar_one() == "query.execute"


@pytest.mark.asyncio
@pytest.mark.real_snapshot_resolver
async def test_execute_refuses_a_newer_published_snapshot(tenant_schema_pool):
    """A persisted future deployment refuses governed queries (Bug-14099, Bug-14098)."""
    from shared.db.model_write_lock_guard import model_write_lock_exempt
    from shared.model_snapshot.serialiser import SNAPSHOT_SCHEMA_VERSION
    from shared.security.predicate_compiler import Principal
    from src.api import routes

    async with _isolated_schema(tenant_schema_pool) as (factory, source, target):
        ids = await _seed(factory, source, target, deployed=True)
        async with factory() as db:
            async with model_write_lock_exempt(db, "test: seed a snapshot from a newer format"):
                version = await db.get(ModelVersion, ids.version)
                version.snapshot_json = {
                    **version.snapshot_json, "schema_version": SNAPSHOT_SCHEMA_VERSION + 1,
                }
                await db.commit()

        user = _user()
        async with factory() as db:
            with pytest.raises(HTTPException) as refusal:
                await routes._handle_execute(
                    routes.ExecuteRequest(
                        model_id=str(ids.model), raw_query=_JOIN_QUERY_SQL, protocol="jdbc",
                    ),
                    db, user_identity=user.email, tenant_id=user.tenant_id,
                    current_user=user, principal=Principal.from_current_user(user),
                )
        assert refusal.value.status_code == 409
        assert refusal.value.detail["error_code"] == "DEPLOYED_SNAPSHOT_INVALID"


@pytest.mark.asyncio
async def test_model_source_timeout_cancels_then_recovers_after_reset(
    tenant_schema_pool, monkeypatch,
):
    """Bug-11046: persisted model timeout reaches real PostgreSQL source I/O."""
    from shared import source_pool
    from shared.config.resolver import clear_cache, delete_setting
    from shared.source_executor import QueryTimeoutError
    from src.api import routes
    from src.execution import dispatcher
    from src.ir.logical_query import RouteDecision

    async with _isolated_schema(tenant_schema_pool) as (factory, source_schema, target_schema):
        ids = await _seed(factory, source_schema, target_schema)
        async with factory() as db:
            schema = (await db.execute(text("SELECT current_schema()"))).scalar_one()
        # The system-wide timeout is the in-memory system value: 4 seconds.
        system_snapshot = dispatcher.system_snapshot_get
        monkeypatch.setattr(dispatcher, "system_snapshot_get", lambda key:
            4 if key == "query.statement_timeout_seconds" else system_snapshot(key)
        )
        clear_cache()
        try:
            parsed = urlparse(_DB_URL.replace("postgresql+asyncpg://", "postgresql://"))
            async with factory() as db:
                conn = await db.get(ProjectConnection, ids.connection)
                conn.encrypted_credentials = encrypt_json({
                    "user": unquote(parsed.username or ""),
                    "password": unquote(parsed.password or ""),
                })
                conn.config = {
                    "host": parsed.hostname, "port": parsed.port or 5432,
                    "database": parsed.path.lstrip("/"), "schema": target_schema,
                }
                db.add(ModelSetting(
                    model_id=ids.model, key="query.statement_timeout_seconds",
                    value_json=1,
                ))
                await db.commit()
            original_snapshot = source_pool.system_snapshot_get
            monkeypatch.setattr(source_pool, "system_snapshot_get", lambda key:
                0.1 if key == "query.statement_timeout_seconds" else original_snapshot(key)
            )
            async with factory() as db:
                db.info["tenant_id"] = _user().tenant_id
                bound = _bound(await db.get(Model, ids.model), ids.amount)
                await attach_fixture_deployed_shape(bound, db)
                model_table = await db.get(ModelTable, ids.fact)

                async def run_source(sql):
                    decision = RouteDecision(
                        route_type="source", rewritten_query=sql,
                        reason="owned source timeout probe", target_dialect="postgres",
                    )
                    bound.source_evidence.rendered_source_tables = {model_table.id: model_table}
                    bound.source_evidence.rendered_dialect = decision.target_dialect
                    bound.source_evidence.rendered_sql = decision.rewritten_query
                    bound.source_evidence.rendered_security_stage = "pre_injection"
                    result = await routes.execute_routed_query(
                        bound, decision, db,
                    )
                    assert result[3].id == ids.source
                    return result[:3]

                with pytest.raises(QueryTimeoutError, match="1s"):
                    await run_source(
                        "SELECT 42 AS value FROM pg_sleep(2)",
                    )
                # The model timeout also overrides the pool's shorter client
                # deadline; the cancelled connection recovers without leakage.
                assert await run_source(
                    "SELECT 42 AS value FROM pg_sleep(0.2)",
                ) == ([{"value": 42}], 0, ["value"])
                await delete_setting(
                    "query.statement_timeout_seconds", tenant_session=db,
                    model_id=ids.model, actor=_user().email,
                )
                # Reset invalidates the existing resolver cache and inherits
                # the system-wide value: this statement exceeds the old 1s cap.
                assert await run_source(
                    "SELECT 42 AS value FROM pg_sleep(2)",
                ) == ([{"value": 42}], 0, ["value"])
        finally:
            await source_pool.close_all_pools()
            source_pool.reset_pool_manager_state()
            clear_cache()


@pytest.mark.asyncio
@pytest.mark.real_snapshot_resolver
@pytest.mark.real_population_resolvers
async def test_http_disconnect_cancels_postgres_and_reuses_the_source_connection(
    tenant_schema_pool, monkeypatch,
):
    from shared import source_executor, source_pool
    from shared.auth.middleware import get_current_user
    from src.main import app

    disconnected = asyncio.Event()
    source_pids = []
    fetch = source_executor._fetch_pg_records_with_columns

    async def observe_fetch(conn, sql, **kwargs):
        if "fact_sales" in sql:
            source_pids.append(conn.get_server_pid())
        return await fetch(conn, sql, **kwargs)

    async def disconnectable_app(scope, receive, send):
        body_received = False

        async def receive_with_disconnect():
            nonlocal body_received
            if body_received:
                await disconnected.wait()
                return {"type": "http.disconnect"}
            message = await receive()
            body_received = not message.get("more_body", False)
            return message

        await app(scope, receive_with_disconnect, send)

    async with _isolated_schema(tenant_schema_pool) as (factory, schema, target):
        ids = await _seed(factory, schema, target, deployed=True)
        user = _user()

        async def caller():
            return user

        async def tenant_db(_tenant_id):
            async with factory() as db:
                yield db

        monkeypatch.setitem(app.dependency_overrides, get_current_user, caller)
        monkeypatch.setattr("shared.db.session.get_tenant_db", tenant_db)
        monkeypatch.setattr(source_executor, "_fetch_pg_records_with_columns", observe_fetch)
        monkeypatch.setattr(source_pool, "MIN_POOL_SIZE", 1)
        monkeypatch.setattr(source_pool, "MAX_POOL_SIZE", 1)
        body = {
            "model_id": str(ids.model), "force_route": "source",
            "raw_query": "SELECT SUM(amount) AS answer FROM g4b03model",
        }

        async with (
            factory() as blocker,
            factory() as observer,
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=disconnectable_app), base_url="http://router",
            ) as client,
        ):
            qualified_fact = f'"{schema}"."fact_sales"'
            await blocker.execute(text(f"LOCK TABLE {qualified_fact} IN ACCESS EXCLUSIVE MODE"))
            blocker_pid = await blocker.scalar(text("SELECT pg_backend_pid()"))
            blocking = text("SELECT :blocker = ANY(pg_blocking_pids(:pid))")

            async def statement_is_blocked():
                while True:
                    if query.done():
                        pytest.fail(f"Query returned before disconnect: {query.result().text}")
                    if source_pids and await observer.scalar(
                        blocking, {"blocker": blocker_pid, "pid": source_pids[-1]},
                    ):
                        return source_pids[-1]
                    await asyncio.sleep(0.01)

            query = asyncio.create_task(client.post("/api/v1/execute", json=body))
            try:
                pid = await asyncio.wait_for(statement_is_blocked(), 5)
                disconnected.set()
                response = await asyncio.wait_for(asyncio.shield(query), 5)
                assert response.status_code == 499
                assert not await observer.scalar(blocking, {"blocker": blocker_pid, "pid": pid})
            finally:
                await blocker.rollback()
                if not query.done():
                    query.cancel()
                    await asyncio.gather(query, return_exceptions=True)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://router",
        ) as client:
            response = await client.post("/api/v1/execute", json=body)
        assert response.status_code == 200, response.text
        assert [int(row["answer"]) for row in response.json()["rows"]] == [35]
        assert source_pids == [pid, pid]


@pytest.mark.asyncio
@pytest.mark.real_snapshot_resolver
@pytest.mark.real_population_resolvers
async def test_headless_range_includes_both_bounds_on_postgres(tenant_schema_pool, monkeypatch):
    from shared.auth.middleware import get_current_user
    from src.main import app

    async with _isolated_schema(tenant_schema_pool) as (factory, schema, target):
        ids = await _seed(factory, schema, target, deployed=True)
        user = _user()

        async def caller():
            return user

        async def tenant_db(_tenant_id):
            async with factory() as db:
                yield db

        monkeypatch.setitem(app.dependency_overrides, get_current_user, caller)
        monkeypatch.setattr("src.api.headless.get_tenant_db", tenant_db)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://router",
        ) as client:
            response = await client.post("/api/v1/headless/query", json={
                "project_id": str(ids.project), "model_id": str(ids.model),
                "measures": ["amount"], "dimensions": ["region_key"],
                "filters": [{"dimension": "region_key", "operator": "inDateRange", "values": ["EMEA", "GHOST"]}],
            })

        assert response.status_code == 200, response.text
        assert {row["region_key"]: int(row["amount"]) for row in response.json()["rows"]} == {
            "EMEA": 30, "GHOST": 5,
        }


@pytest.mark.asyncio
@pytest.mark.real_snapshot_resolver
@pytest.mark.real_population_resolvers
async def test_g4_r2_b03_real_explain_rls_is_read_only_and_execute_refusal_is_durable(
    tenant_schema_pool,
    monkeypatch,
):
    """B03: explain has RLS evidence without mutation; execute refusal commits."""
    import src.security.persona_gate as qr_persona_gate

    monkeypatch.setitem(bootstrap._SNAPSHOT, "pocket.enabled", True)
    monkeypatch.setattr(pocket_matcher, "get_setting", _true_setting)

    async with _isolated_schema(tenant_schema_pool) as (
        factory, source_schema, target_schema,
    ):
        ids = await _seed(factory, source_schema, target_schema, deployed=True)
        user = _user()

        async def _db(_tenant):
            async with factory() as db:
                yield db

        import src.api.routes as routes
        from src.semantic.snapshot_resolver import (
            reset_request_pins,
            resolve_deployed_shape,
        )

        async def _bound_for_deployed_snapshot():
            # Direct handler calls share this test's asyncio context; a real
            # HTTP request gets a fresh request-scoped deployment pin.
            reset_request_pins()
            async with factory() as db:
                model = await db.get(Model, ids.model)
                model.project = await db.get(Project, ids.project)
                shape = await resolve_deployed_shape(model, db)
                assert shape is not None
                region_dimension = shape.dimensions_by_id.get(
                    str(ids.region_dimension),
                )
                assert region_dimension is not None
                bound = _bound(
                    model, ids.amount, ids.region_key, ids.measure,
                    region_dimension,
                )
                bound.deployed_shape = shape
                source_table = bound.deployed_shape.tables_by_id.get(
                    str(ids.fact)
                )
                assert source_table is not None
                assert source_table.get("source_id") == str(ids.source)
                return bound

        async def _execute(body):
            bound = await _bound_for_deployed_snapshot()
            request = SimpleNamespace(headers={})
            with (
                patch('shared.db.session.get_tenant_db', _db),
                patch('shared.auth.project_access.load_authorized_model', new=AsyncMock(return_value=bound.model)),
                patch.object(
                    qr_persona_gate, "resolve_execution_persona",
                    new=AsyncMock(return_value=None),
                ),
                patch('src.security.persona_gate.bind_query_with_persona_surface', new=AsyncMock(return_value=bound)),
            ):
                return await routes.execute_query(
                    body, request=request, current_user=user,
                    x_simulate_principal=None, x_simulate_roles=None,
                    x_simulate_groups=None, x_simulate_claims=None,
                )

        explain_body = routes.ExecuteRequest(
            model_id=str(ids.model), raw_query=_JOIN_QUERY_SQL,
            protocol="jdbc",
        )
        # Call the production /explain function and only replace expensive
        # auth/persona/bind dependencies.  The parser, route_query, RLS
        # compiler, pocket matcher, and trace builder remain real.
        bound = await _bound_for_deployed_snapshot()
        with (
            patch('shared.db.session.get_tenant_db', _db),
            patch('shared.auth.project_access.load_authorized_model', new=AsyncMock(return_value=bound.model)),
            patch.object(qr_persona_gate, "resolve_execution_persona", new=AsyncMock(return_value=None)),
            patch('src.security.persona_gate.bind_query_with_persona_surface', new=AsyncMock(return_value=bound)),
        ):
            explained = await routes.explain_query(
                explain_body,
                current_user=user,
                x_simulate_principal=None,
                x_simulate_roles=None,
                x_simulate_groups=None,
                x_simulate_claims=None,
            )

        assert explained.route_type == "pocket", {
            "reason": explained.reason,
            "router_steps": [
                step.data for step in explained.trace.steps
                if step.stage == "router"
            ],
            "aggregate_skipped_reasons": explained.aggregate_skipped_reasons,
        }
        assert explained.pocket_id == str(ids.pocket)
        assert explained.security_rules_applied == [str(ids.rls_rule)]

        # Explain, like every matching read, does not persist the proof it evaluated.
        async with factory() as db:
            pocket = await db.get(PocketDefinition, ids.pocket)
            assert (
                pocket.status, pocket.population_eligibility,
                pocket.population_eligibility_reason,
                pocket.population_proof_fingerprint,
            ) == ("fresh", "unknown", None, None)

        # The independent oracle confirms the grouped answer from the deployed
        # LEFT join. GHOST has a fact row but no dimension row, so it remains in
        # the NULL-region group until the next version is deployed.
        async with factory() as db:
            left_rows = (await db.execute(text(
                f'SELECT d.region, SUM(f.amount) AS sum '
                f'FROM "{source_schema}"."fact_sales" f '
                f'LEFT JOIN "{source_schema}"."dim_region" d '
                "ON f.region_key = d.region "
                "WHERE f.region_key IN ('EMEA', 'GHOST') AND f.amount > 0 "
                "GROUP BY d.region ORDER BY d.region NULLS FIRST"
            ))).mappings().all()
        expected_left = [
            {"region": row["region"], "sum": row["sum"]}
            for row in left_rows
        ]
        assert expected_left == [
            {"region": None, "sum": 5}, {"region": "EMEA", "sum": 30},
        ]

        # Warm the deployed v1 pocket route and confirm its RLS-filtered rows.
        v1_body = explain_body.model_copy(update={"force_route": "pocket"})
        v1_served = await _execute(v1_body)
        assert v1_served.route_type == "pocket"
        assert v1_served.pocket_id == str(ids.pocket)
        assert sorted(v1_served.rows, key=lambda row: str(row["region"])) == sorted(
            expected_left, key=lambda row: str(row["region"]),
        )

        # A saved draft join edit is not the deployed model. Evict the result
        # cache so the next answer must be produced from the published v1
        # snapshot rather than a cached pre-edit result.
        async with factory() as db:
            join = await db.get(Join, ids.join)
            join.join_type = "inner"
            await db.commit()
        await routes._evict_model_caches(str(ids.model))
        draft_served = await _execute(v1_body)
        assert draft_served.route_type == "pocket"
        assert draft_served.pocket_id == str(ids.pocket)
        assert sorted(draft_served.rows, key=lambda row: str(row["region"])) == sorted(
            expected_left, key=lambda row: str(row["region"]),
        )

        # Materialise v2 from the edited graph and atomically advance the same
        # deployment identity fields the model-service deploy owner publishes.
        # Keep the warmed result cache: the new deployed identity must prevent
        # a stale v1 answer from masking the old-pocket refusal.
        async with factory() as db:
            model = await db.get(Model, ids.model)
            version2 = ModelVersion(
                id=ids.next_version, model_id=ids.model, version_number=2,
                snapshot_json=await snapshot_model(ids.model, db),
                created_by="g4-b03-test",
            )
            db.add(version2)
            await db.flush()
            model.deployed_version_id = ids.next_version
            model.deploy_epoch = 5
            await db.commit()

        with pytest.raises(HTTPException) as refusal:
            await _execute(v1_body)

        assert refusal.value.status_code == 422
        assert refusal.value.detail["error_type"] == "no_aggregate_match"

        # The deployed v2 source query now uses the filtering INNER join. The
        # GHOST fact no longer contributes, and the independent source oracle
        # agrees with the governed forced-source route.
        v2_body = explain_body.model_copy(update={"force_route": "source"})
        source_served = await _execute(v2_body)
        async with factory() as db:
            inner_rows = (await db.execute(text(
                f'SELECT d.region, SUM(f.amount) AS sum '
                f'FROM "{source_schema}"."fact_sales" f '
                f'INNER JOIN "{source_schema}"."dim_region" d '
                "ON f.region_key = d.region "
                "WHERE f.region_key IN ('EMEA', 'GHOST') AND f.amount > 0 "
                "GROUP BY d.region ORDER BY d.region NULLS FIRST"
            ))).mappings().all()
        expected_inner = [
            {"region": row["region"], "sum": row["sum"]}
            for row in inner_rows
        ]
        assert expected_inner == [{"region": "EMEA", "sum": 30}]
        assert source_served.route_type == "source"
        assert source_served.executed_deployed_version_id == str(ids.next_version)
        assert source_served.executed_deploy_epoch == 5
        assert "left join" not in (source_served.routed_sql or "").lower()
        assert source_served.rows == expected_inner

        async with factory() as db:
            pocket = await db.get(PocketDefinition, ids.pocket)
            failure = (
                await db.execute(
                    select(QueryLog)
                    .where(
                        QueryLog.raw_query == v1_body.raw_query,
                        QueryLog.status == "error",
                        QueryLog.error_type == "no_aggregate_match",
                    )
                )
            ).scalars().first()
            assert (
                pocket.status, pocket.population_eligibility,
                pocket.population_eligibility_reason,
                pocket.built_for_version_id, pocket.built_for_epoch,
                pocket.row_count,
            ) == (
                "fresh", "unknown", None, ids.version, 4, 4,
            )
            # Serving proves the population for each query's plan; matching
            # never writes that verdict to the pocket (Bug-13643).
            assert pocket.population_proof_fingerprint is None
            assert failure is not None
            assert failure.status == "error"
            assert failure.error_type == "no_aggregate_match"
