"""A fiscal calendar's whole lifecycle keeps accelerated totals equal to source.

Real Postgres for both the tenant metadata and the source tables (a separate
schema in the same disposable database). The real calendar and hierarchy
handlers run: Bind existing, batch date hierarchies, Bind existing again with
other columns or another type, Generate (real DDL executed on the source
schema), and the calendar edit. Only the gateway probes are replaced, by
direct ``information_schema`` reads of the same database.

At every step two totals by fiscal year are compared:

- source: the fact joined to the physical calendar through the columns the
  calendar registration declares;
- accelerated: what the model serves. A ``fresh`` time-grained aggregate is
  served from its table (the binder serves ``status == "fresh"`` only);
  otherwise the generated hierarchy's own metadata (level key, caption, join)
  is queried against the source.

The aggregate table is built from that same hierarchy metadata, standing in
for the router-compiled build.

Guards: Bug-11687 (re-bind invalidates time-grained aggregates), Bug-11688
(remapped period columns re-key generated levels and dimensions), Bug-11689
(a type change is accepted on bound and generated calendars and triggers
Generate for the new type, with a warning until the mapping is redone;
hierarchies built for the old type are named in a warning and reported by
Hierarchy Health), Bug-11690 (Generate over a bound calendar re-points
aliases, levels and captions at the generated columns), Bug-11691 (a
generated table stays generated across a re-bind; a new fiscal start month is
accepted on bound and generated calendars and triggers Generate for it, with
a warning until the mapping is redone), Bug-11698
(Generate refuses to drop a column a hand-built field uses).

Skipped unless ``TESSALLITE_VERSIONING_DB_URL`` points at a reachable Postgres.
"""
from __future__ import annotations

import asyncio
import copy
import json
import os
import sys
import tempfile
import types
import uuid
from contextlib import asynccontextmanager
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import httpx
from fastapi import HTTPException
from sqlalchemy import delete, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from shared.auth.middleware import CurrentUser
from shared.config.resolver import clear_cache, set_setting
from shared.connector_qualify import quote_identifier
from shared.db.model_lock import acquire_model_definition_lock
from shared.tests.schema_setup import empty_reused_schema
from shared.tests.real_pg import registered_tenant_authority
from shared.source_pool import close_all_pools, reset_pool_manager_state
from shared.semantic.fiscal_year_labels import FISCAL_YEAR_LABEL_SETTING
from shared.db.models import (
    AggregateDefinition,
    CalendarHistoryProvenance,
    CalendarTable,
    DataSource,
    DataTarget,
    Dimension,
    HierarchyDefinition,
    HierarchyLevel,
    HierarchyLevelAttribute,
    Join,
    Measure,
    Model,
    ModelColumn,
    ModelTable,
    ModelVersion,
    Project,
    ProjectConnection,
    UserDefinedAttribute,
    UserDefinedAttributeColumnRef,
)
from shared.schemas.pydantic_models import (
    HierarchyBatchDateRequest, HierarchyGenerateDateRequest, HierarchyUpdate, HierarchyLevelUpdate,
    HierarchyLevelCreate, HierarchyLevelAttributeCreate,
    HierarchyReorderRequest,
)
from shared.model_snapshot.serialiser import snapshot_model
from shared.security.credential_crypto import encrypt_json
from shared.semantic.variant_date import hierarchy_built_on
from src.api import calendar as calendar_api

_PRODUCTION_CALENDAR_EXECUTE_DDL = calendar_api._execute_ddl
_PRODUCTION_CALENDAR_LOAD_SOURCE = calendar_api._load_source_with_connection
from src.api import hierarchies as hierarchies_api
from src.api.hierarchy_health import _check_hierarchy_health

from tests.integration.test_versioning_consistency_db import _DB_URL, _isolated_schema
from tests.service_modules import import_service

_PRODUCTION_INTROSPECT_BATCH = hierarchies_api._introspect_batch_via_router

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not _DB_URL, reason="no DB URL configured"),
]

_USER = CurrentUser(tenant_id="acme", user_id="u@test", email="u@test", role="admin", raw_token="token")


def _q(name: str) -> str:
    return ".".join(f'"{part}"' for part in name.split("."))


def _is_bounded_calendar_history_lookup(statement) -> bool:
    """Recognize the one-row JSON-path projection used before source DDL."""
    sql = str(statement).lower()
    return (
        "calendar_history_provenance" in sql
        and "generated_metadata" in sql
        and "limit" in sql
        and len(statement.column_descriptions) == 4
    )


@asynccontextmanager
async def _calendar_run(tenant_schema_pool):
    with pytest.MonkeyPatch.context() as monkeypatch:
        async with registered_tenant_authority(_DB_URL, monkeypatch, tenant_id=_USER.tenant_id):
            try:
                async with _calendar_run_with_schema(tenant_schema_pool) as run:
                    yield run
            finally:
                await close_all_pools()
                reset_pool_manager_state()


@asynccontextmanager
async def _calendar_run_with_schema(tenant_schema_pool):
    src = f"src_{uuid.uuid4().hex[:12]}"
    baseline_schema = src + "_baseline"
    ctx = None
    completed = False
    source_engine = create_async_engine(_DB_URL, future=True)
    async with source_engine.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{src}"'))
        await conn.execute(text(
            f'CREATE TABLE "{src}".sales AS SELECT d::date AS sale_date, '
            f"(EXTRACT(MONTH FROM d) * 10 + EXTRACT(YEAR FROM d) - 2000)::numeric AS amount "
            f"FROM generate_series('2023-01-01'::date, '2025-12-01'::date, '1 month') d"
        ))
        # A modeller's calendar with its own column names: April and July
        # fiscal years side by side, the April year again under a second name,
        # and a caption for the April year.
        await conn.execute(text(
            f'CREATE TABLE "{src}".fin_cal AS SELECT d::date AS business_day, '
            f"(CASE WHEN EXTRACT(MONTH FROM d) >= 4 THEN EXTRACT(YEAR FROM d) "
            f"ELSE EXTRACT(YEAR FROM d) - 1 END)::int AS fy_apr, "
            f"(CASE WHEN EXTRACT(MONTH FROM d) >= 4 THEN EXTRACT(YEAR FROM d) "
            f"ELSE EXTRACT(YEAR FROM d) - 1 END)::int AS fiscal_year_apr, "
            f"(CASE WHEN EXTRACT(MONTH FROM d) >= 7 THEN EXTRACT(YEAR FROM d) "
            f"ELSE EXTRACT(YEAR FROM d) - 1 END)::int AS fy_jul, "
            f"((EXTRACT(MONTH FROM d)::int + 8) % 12 + 1) AS per_apr, "
            f"'FY' || (CASE WHEN EXTRACT(MONTH FROM d) >= 4 THEN EXTRACT(YEAR FROM d) "
            f"ELSE EXTRACT(YEAR FROM d) - 1 END)::int AS fy_caption "
            f"FROM generate_series('2023-01-01'::date, '2025-12-31'::date, '1 day') d"
        ))

    async def _physical_columns(table_name: str) -> set[str]:
        schema, table = table_name.split(".")
        async with source_engine.connect() as conn:
            return set((await conn.execute(text(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = :s AND table_name = :t"
            ), {"s": schema, "t": table})).scalars().all())

    async def _probe_source_exists(table_name, *_a, **_k):
        if not await _physical_columns(table_name):
            raise calendar_api.SourceTableNotFoundError(table_name)

    async def _verify_table_exists(table_name, *_a, **_k):
        if not await _physical_columns(table_name):
            raise HTTPException(status_code=422, detail=f"{table_name} not found")

    async def _connection_introspect(path, body, _bearer, **_kwargs):
        assert path == "discover-columns"
        if "model_table_id" in body:
            async with factory() as session:
                physical = await session.scalar(select(ModelTable.physical_name).where(
                    ModelTable.id == uuid.UUID(str(body["model_table_id"])),
                ))
            assert physical
            schema_name, _, table_name = physical.rpartition(".")
            schema_name = schema_name or src
        else:
            assert body["connection_id"]
            schema_name, table_name = body["schema"], body["table"]
        async with source_engine.connect() as conn:
            rows = (await conn.execute(text(
                "SELECT column_name, data_type, (is_nullable = 'YES') AS is_nullable "
                "FROM information_schema.columns WHERE table_schema = :s AND table_name = :t"
            ), {"s": schema_name, "t": table_name})).mappings().all()
        return [dict(row) for row in rows]

    async def _introspect_batch(_model_id, queries, _bearer, *, source_id=None):
        results = {}
        async with source_engine.connect() as conn:
            for key, sql in queries:
                result = await conn.execute(text(sql))
                results[key] = ([dict(row._mapping) for row in result], list(result.keys()), None)
        return results

    async def _execute_ddl(_connection, ddl, _db, **_kwargs):
        async with source_engine.begin() as conn:
            raw = await conn.get_raw_connection()
            await raw.driver_connection.execute(ddl)  # the multi-statement script as emitted

    try:
        async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
            async with factory() as db:
                project, model, conn_id, source, target = (uuid.uuid4() for _ in range(5))
                endpoint = make_url(_DB_URL)
                credentials = encrypt_json({
                    "host": endpoint.host, "port": endpoint.port, "database": endpoint.database,
                    "username": endpoint.username, "password": endpoint.password,
                })
                db.add(Project(id=project, slug=f"p-{project.hex[:8]}", display_name="P"))
                db.add(ProjectConnection(
                    id=conn_id, project_id=project, display_name="C",
                    connection_type="postgresql", encrypted_credentials=credentials,
                    config={"write_access": True},
                ))
                await db.flush()
                db.add(Model(
                    id=model, project_id=project, slug=f"m-{model.hex[:8]}",
                    display_name="M", seed=uuid.uuid4().hex,
                ))
                await db.flush()
                db.add(DataSource(
                    id=source, model_id=model, project_connection_id=conn_id,
                    source_type="postgresql", display_name="S", config={}, default_schema=src,
                ))
                db.add(DataTarget(
                    id=target, model_id=model, project_connection_id=conn_id,
                    target_type="postgresql", display_name="T",
                ))
                await db.flush()
                fact = ModelTable(
                    model_id=model, source_id=source, table_type="fact",
                    physical_name=f"{src}.sales", alias="sales", display_name="Sales",
                )
                db.add(fact)
                await db.flush()
                db.add_all([
                    ModelColumn(model_table_id=fact.id, column_name="sale_date", data_type="date"),
                    ModelColumn(model_table_id=fact.id, column_name="amount", data_type="numeric"),
                ])
                await db.commit()

                async def _tenant_db(_tenant_id):
                    yield db

                @asynccontextmanager
                async def _system_lock_db():
                    from shared.db.session import SystemSessionLocal

                    async with SystemSessionLocal() as session:
                        yield session

                connection = types.SimpleNamespace(
                    id=conn_id, project_id=project,
                    connection_type="postgresql", config={"write_access": True}, encrypted_credentials=credentials,
                )
                source_ref = types.SimpleNamespace(id=source, config={}, default_schema=src)
                with (
                    patch.object(calendar_api, "get_tenant_db", new=_tenant_db),
                    patch.object(calendar_api, "calendar_storage_guard_db", new=_system_lock_db),
                    patch.object(calendar_api, "acquire_model_definition_lock", new=acquire_model_definition_lock),
                    patch.object(hierarchies_api, "acquire_model_definition_lock", new=acquire_model_definition_lock),
                    patch.object(hierarchies_api, "get_tenant_db", new=_tenant_db),
                    patch.object(calendar_api, "_extract_bearer", new=lambda _r: "token"),
                    patch.object(
                        calendar_api, "_load_source_with_connection",
                        new=lambda *_a, **_k: _async_value((source_ref, connection)),
                    ),
                    patch.object(calendar_api, "_verify_table_exists", new=_verify_table_exists),
                    patch.object(calendar_api, "verify_source_table_exists", new=_probe_source_exists),
                    patch("src.api.connections._connection_introspect_via_router", new=_connection_introspect),
                    patch.object(calendar_api, "_execute_ddl", new=_execute_ddl),
                    patch.object(calendar_api, "_introspect_batch_via_router", new=_introspect_batch),
                    patch.object(hierarchies_api, "_introspect_batch_via_router", new=_introspect_batch),
                ):
                    ctx = types.SimpleNamespace(
                        db=db, source_engine=source_engine, src=src, project=project,
                        model=model, source=source, target=target, fact_id=fact.id,
                        calendar_name=f"{src}.fin_cal", connection=connection, source_ref=source_ref, compiler=None,
                    )
                    # Build the fixture once per calendar type. Independent
                    # destructive branches restore committed data, never fake
                    # commits or share an uncommitted savepoint.
                    tables = (Project.__table__, ProjectConnection.__table__,
                              Model.__table__, DataSource.__table__, DataTarget.__table__,
                              ModelTable.__table__, ModelColumn.__table__)
                    seed = [(table, [dict(row) for row in (await db.execute(
                        select(table))).mappings().all()]) for table in tables]
                    source_id = source
                    connection_state = copy.deepcopy(connection.__dict__)
                    source_state = copy.deepcopy(source_ref.__dict__)
                    async with source_engine.begin() as baseline:
                        raw = await baseline.get_raw_connection()
                        await raw.driver_connection.execute(
                            f'CREATE SCHEMA "{baseline_schema}"; '
                            f'CREATE TABLE "{baseline_schema}".sales AS TABLE "{src}".sales; '
                            f'CREATE TABLE "{baseline_schema}".fin_cal AS TABLE "{src}".fin_cal')

                    async def reset():
                        await db.rollback()
                        db.expunge_all()
                        async with factory() as restore:
                            await empty_reused_schema(await restore.connection(), _schema)
                            for table, rows in seed:
                                if rows:
                                    await restore.execute(table.insert(), copy.deepcopy(rows))
                            await restore.commit()
                        async with source_engine.begin() as restore:
                            raw = await restore.get_raw_connection()
                            await raw.driver_connection.execute(
                                f'DROP SCHEMA "{src}" CASCADE; CREATE SCHEMA "{src}"; '
                                f'CREATE TABLE "{src}".sales AS TABLE "{baseline_schema}".sales; '
                                f'CREATE TABLE "{src}".fin_cal AS TABLE "{baseline_schema}".fin_cal')
                        ctx.source = source_id
                        connection.__dict__.clear()
                        connection.__dict__.update(copy.deepcopy(connection_state))
                        source_ref.__dict__.clear()
                        source_ref.__dict__.update(copy.deepcopy(source_state))
                        clear_cache()

                    ctx.reset = reset
                    yield ctx
                    completed = True
    finally:
        compiler_error = None
        if ctx is not None and ctx.compiler is not None:
            ctx.compiler.stdin.close()
            try:
                await asyncio.wait_for(ctx.compiler.wait(), 15)
            except TimeoutError:
                ctx.compiler.kill()
                await ctx.compiler.wait()
            ctx.compiler_errors.seek(0)
            if completed and ctx.compiler.returncode != 0:
                compiler_error = ctx.compiler_errors.read().decode()
            ctx.compiler_errors.close()
        async with source_engine.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{src}" CASCADE'))
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{baseline_schema}" CASCADE'))
        await source_engine.dispose()
        assert compiler_error is None, compiler_error


@asynccontextmanager
async def _lifecycle(run):
    await run.reset()
    yield run


async def _async_value(value):
    return value


def _route(ctx):
    return dict(request=MagicMock(), project_id=ctx.project, model_id=ctx.model, source_id=ctx.source)


async def _bind(ctx, **columns):
    if columns.get("history_provenance") and "year_caption_column" not in columns:
        # Replay the complete recorded request, as the calendar dialog does.
        record = (await ctx.db.execute(select(CalendarHistoryProvenance).where(
            CalendarHistoryProvenance.token == uuid.UUID(columns["history_provenance"]),
        ))).scalar_one()
        columns["year_caption_column"] = record.generated_metadata["calendar_after"]["year_caption_column"]
    body = {
        "table_name": ctx.calendar_name, "calendar_type": "fiscal",
        "fiscal_year_start_month": 4, **columns,
    }
    return await calendar_api.bind_calendar(
        **_route(ctx), body=calendar_api.CalendarBindRequest(**body), current_user=_USER,
    )


async def _generate(ctx, fiscal_year_start_month, calendar_type="fiscal", *, confirm_rebuild=None):
    if confirm_rebuild is None:
        # Most lifecycle cases deliberately replace the fixture's unregistered
        # fin_cal. Consent-specific cases invoke the public handler explicitly.
        registered = (await ctx.db.execute(select(CalendarTable.id).where(
            CalendarTable.data_source_id == ctx.source,
        ))).scalars().all()
        confirm_rebuild = not registered
    return await calendar_api.auto_create_calendar(
        project_id=ctx.project, model_id=ctx.model, source_id=ctx.source,
        body=calendar_api.CalendarAutoCreateRequest(
            table_name=ctx.calendar_name, calendar_type=calendar_type,
            fiscal_year_start_month=fiscal_year_start_month,
            start_date=date(2023, 1, 1), end_date=date(2025, 12, 31),
            confirm_rebuild=confirm_rebuild,
        ),
        current_user=_USER,
    )


async def _check_generate_cannot_bypass_bound_table_confirmation_with_full_source_qualification(run):
    """Bug-11765 / Bug-158: Generate must resolve the same registration as Bind."""
    async with _lifecycle(run) as ctx:
        registered = await _bind(ctx, date_column="business_day", year_column="fy_apr")
        # Discovery can store dataset.table while a later request is qualified
        # as project.dataset.table. Exercise that existing identity rule with
        # the real metadata query, without executing dialect-specific DDL.
        connection = types.SimpleNamespace(
            connection_type="bigquery", config={"project_id": "project"}, encrypted_credentials=None,
        )
        with patch.object(calendar_api, "_load_source_with_connection", new=lambda *_a, **_k: _async_value((ctx.source_ref, connection))):
            with pytest.raises(HTTPException) as refused:
                await _generate(ctx, 4)
        assert refused.value.status_code == 409
        assert refused.value.detail["code"] == "CALENDAR_REBUILD_CONFIRMATION_REQUIRED"
        assert refused.value.detail["table_name"] == registered.table_name
        await ctx.db.rollback()
        assert (await _calendar(ctx)).autocreated is False
        async with ctx.source_engine.connect() as conn:
            assert (await conn.execute(text(
                f'SELECT COUNT(fy_apr) FROM {_q(ctx.calendar_name)}'
            ))).scalar_one() == 1096


async def _check_legacy_short_registration_preserves_consent_and_reuses_identity(run, entry):
    """Bug-12060: classification's older short-name state remains supported."""
    async with _lifecycle(run) as ctx:
        table = ModelTable(
            model_id=ctx.model, source_id=ctx.source, physical_name="fin_cal",
            alias="legacy_calendar", display_name="Legacy calendar", table_type="calendar",
        )
        ctx.db.add(table)
        await ctx.db.flush()
        ctx.db.add(ModelColumn(model_table_id=table.id, column_name="business_day", data_type="date"))
        cal = CalendarTable(
            data_source_id=ctx.source, table_name="fin_cal", dialect="postgresql",
            date_column="business_day", calendar_type="fiscal", fiscal_year_start_month=4,
            autocreated=False,
        )
        ctx.db.add(cal)
        await ctx.db.flush()
        table.calendar_table_id = cal.id
        if entry == "dependency_guard":
            column = (await ctx.db.execute(select(ModelColumn).where(
                ModelColumn.model_table_id == table.id,
            ))).scalar_one()
            ctx.db.add(Dimension(model_id=ctx.model, name="Authored date", source_column_id=column.id))
        cal_id, table_id = cal.id, table.id
        await ctx.db.commit()
        async with ctx.source_engine.connect() as conn:
            before = (await conn.execute(text(
                f'SELECT to_regclass(:name)::oid, jsonb_agg(to_jsonb(c) ORDER BY business_day) '
                f'FROM {_q(ctx.calendar_name)} c'
            ), {"name": ctx.calendar_name})).one()
        snapshot = await snapshot_model(ctx.model, ctx.db)
        snapshot.pop("exported_at")
        with pytest.raises(HTTPException) as refused:
            await _generate(ctx, 4)
        assert refused.value.status_code == 409
        assert refused.value.detail["code"] == "CALENDAR_REBUILD_CONFIRMATION_REQUIRED"
        await ctx.db.rollback()
        after = await snapshot_model(ctx.model, ctx.db)
        after.pop("exported_at")
        assert after == snapshot
        async with ctx.source_engine.connect() as conn:
            assert (await conn.execute(text(
                f'SELECT to_regclass(:name)::oid, jsonb_agg(to_jsonb(c) ORDER BY business_day) '
                f'FROM {_q(ctx.calendar_name)} c'
            ), {"name": ctx.calendar_name})).one() == before
        if entry == "dependency_guard":
            with pytest.raises(HTTPException) as blocked:
                await _generate(ctx, 4, confirm_rebuild=True)
            assert blocked.value.status_code == 409
            assert "Authored date" in str(blocked.value.detail)
            await ctx.db.rollback()
            async with ctx.source_engine.connect() as conn:
                assert (await conn.execute(text(
                    f'SELECT to_regclass(:name)::oid, jsonb_agg(to_jsonb(c) ORDER BY business_day) '
                    f'FROM {_q(ctx.calendar_name)} c'
                ), {"name": ctx.calendar_name})).one() == before
            return
        if entry == "bind":
            response = await _bind(ctx, date_column="business_day", year_column="fy_apr")
        else:
            response = await _generate(ctx, 4, confirm_rebuild=True)
        assert response.id == cal_id
        assert (await ctx.db.execute(select(CalendarTable))).scalar_one().id == cal_id
        tables = (await ctx.db.execute(select(ModelTable).where(
            ModelTable.calendar_table_id == cal_id,
        ))).scalars().all()
        assert [row.id for row in tables] == [table_id]
        # Classification uses the same physical identity, even after Bind/Generate.
        with patch.object(calendar_api, "resolve_source_connection", new=lambda *_a, **_k: _async_value(ctx.connection)):
            reused = await calendar_api.auto_register_calendar_from_classification(ctx.db, tables[0])
        assert reused.id == cal_id


async def _check_short_registration_does_not_match_another_schema(run):
    """Bug-12060: an explicit schema must not steal the default-schema calendar."""
    async with _lifecycle(run) as ctx:
        registered = await _bind(ctx, date_column="business_day", year_column="fy_apr")
        registered_id = registered.id
        cal = await _calendar(ctx)
        cal.table_name = "fin_cal"
        await ctx.db.commit()
        other = f"other_{uuid.uuid4().hex[:12]}"
        async with ctx.source_engine.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{other}"'))
        try:
            response = await calendar_api.auto_create_calendar(
                project_id=ctx.project, model_id=ctx.model, source_id=ctx.source,
                body=calendar_api.CalendarAutoCreateRequest(
                    table_name=f"{other}.fin_cal", start_date=date(2024, 1, 1),
                    end_date=date(2024, 12, 31), calendar_type="fiscal", fiscal_year_start_month=4,
                ), current_user=_USER,
            )
            assert response.id != registered_id
            assert response.table_name == f"{other}.fin_cal"
            assert (await ctx.db.get(CalendarTable, registered_id)).table_name == "fin_cal"
            assert len((await ctx.db.execute(select(CalendarTable))).scalars().all()) == 2
            async with ctx.source_engine.connect() as conn:
                assert (await conn.execute(text(f'SELECT COUNT(business_day) FROM {_q(ctx.calendar_name)}'))).scalar_one() == 1096
                assert (await conn.execute(text(f'SELECT COUNT(date_key) FROM "{other}".fin_cal'))).scalar_one() == 366
        finally:
            async with ctx.source_engine.begin() as conn:
                await conn.execute(text(f'DROP SCHEMA "{other}" CASCADE'))


async def _check_delayed_regeneration_publishes_metadata_only_after_the_rebuild(
    run, entry, later_change,
):
    """F1: no caller can observe new metadata before the matching source rebuild.

    Bug-13236: the rebuild runs with no model lock held, so a metadata-only
    edit of the same calendar commits while it runs; the attach then restates
    the rebuilt table's mapping on top (last writer wins). Owner decision
    2026-11-07: concurrent rebuilds of one calendar are not serialized.
    """
    from src.api import calendar_physical

    async with _lifecycle(run) as ctx:
        registered = await _generate(ctx, 4)
        factory = async_sessionmaker(ctx.db.bind, expire_on_commit=False)
        async def independent_sessions(_tenant_id):
            async with factory() as session:
                yield session
        building, resume = asyncio.Event(), asyncio.Event()
        real_build = calendar_physical.build_calendar_table
        async def delayed_build(plan, execute):
            building.set()
            await resume.wait()
            return await real_build(plan, execute)
        async def earlier_change():
            if entry == "update":
                return await calendar_api.update_calendar(
                    **_route(ctx), calendar_id=registered.id,
                    body=calendar_api.CalendarUpdateRequest(fiscal_year_start_month=7),
                    current_user=_USER,
                )
            return await _bind(ctx, fiscal_year_start_month=7, date_column="date_key",
                year_column="year_no", month_column=registered.month_column, year_caption_column="year_label")
        updates = ({"year_caption_column": None} if later_change == "caption_only"
                   else {"month_column": "week_no"})
        with (patch.object(calendar_api, "get_tenant_db", new=independent_sessions),
              patch.object(calendar_physical, "build_calendar_table", new=delayed_build)):
            task = asyncio.create_task(earlier_change())
            try:
                await asyncio.wait_for(building.wait(), timeout=10)
                # The check phase has ended and released the model lock; the
                # model still shows the old settings while the table is rebuilt.
                async with factory() as observer:
                    assert (await observer.get(CalendarTable, registered.id)).fiscal_year_start_month == 4
                await asyncio.wait_for(calendar_api.update_calendar(
                    **_route(ctx), calendar_id=registered.id,
                    body=calendar_api.CalendarUpdateRequest(**updates), current_user=_USER,
                ), timeout=20)
                resume.set()
                response = await asyncio.wait_for(task, timeout=20)
                assert any("rebuilt" in warning for warning in response.warnings)
            finally:
                resume.set()
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        calendar = await _calendar(ctx)
        assert calendar.fiscal_year_start_month == 7
        async with ctx.source_engine.connect() as source:
            actual = (await source.execute(text(
                f'SELECT min(date_key), max(date_key), count(*) FROM {_q(ctx.calendar_name)}'
            ))).one()
            assert (await source.execute(text(
                f"SELECT year_no FROM {_q(ctx.calendar_name)} WHERE date_key = '2025-05-01'"
            ))).scalar_one() == 2024
        assert tuple(actual) == (date(2023, 1, 1), date(2025, 12, 31), 1096)
        histories = (await ctx.db.execute(select(CalendarHistoryProvenance).where(
            CalendarHistoryProvenance.calendar_id == registered.id,
        ))).scalars().all()
        assert len(histories) == 2
        # The attach of a rebuild restates the mapping of the table it built
        # (Update through regeneration, Bind through its request), so it
        # replaces the edit made during the build: the last writer wins.
        assert calendar.year_caption_column == "year_label"
        assert calendar.month_column == registered.month_column


async def _check_history_round_trip_uses_source_scoped_table_identity(run, stored_name, requested_name):
    """Bug-12085: Generate, Undo, Redo, Undo accept equivalent name spellings."""
    async with _lifecycle(run) as ctx:
        original = await _generate(ctx, 4)
        cal = await ctx.db.get(CalendarTable, original.id)
        if stored_name == "short":
            cal.table_name = "fin_cal"
            await ctx.db.commit()
        before = await snapshot_model(ctx.model, ctx.db)
        before.pop("exported_at")
        requested = "fin_cal" if requested_name == "short" else ctx.calendar_name
        generated = await calendar_api.auto_create_calendar(
            project_id=ctx.project, model_id=ctx.model, source_id=ctx.source,
            body=calendar_api.CalendarAutoCreateRequest(
                table_name=requested, calendar_type="fiscal", fiscal_year_start_month=4,
                start_date=date(2023, 1, 1), end_date=date(2025, 12, 31),
            ), current_user=_USER,
        )
        token = generated.history_provenance["token"]
        for turn in range(2):
            await calendar_api.undo_auto_created_calendar(
                project_id=ctx.project, model_id=ctx.model, source_id=ctx.source,
                calendar_id=cal.id, body=calendar_api.CalendarUndoRequest(history_provenance=token),
                current_user=_USER,
            )
            after = await snapshot_model(ctx.model, ctx.db)
            after.pop("exported_at")
            assert after == before
            if turn == 0:
                redone = await _bind(
                    ctx, table_name=requested,
                    **{field: getattr(generated, field) for field in calendar_api._CALENDAR_COLUMN_FIELDS},
                    history_provenance=token,
                )
                assert redone.id == generated.id
        async with ctx.source_engine.connect() as source:
            assert (await source.execute(text(
                f'SELECT COUNT(date_key) FROM {_q(ctx.calendar_name)}'
            ))).scalar_one() == 1096


async def _check_history_provenance_rejects_a_different_physical_identity(run, mismatch):
    """Bug-12085: accepting short names must not widen history authority."""
    async with _lifecycle(run) as ctx:
        generated = await _generate(ctx, 4)
        token = generated.history_provenance["token"]
        provenance = (await ctx.db.execute(select(CalendarHistoryProvenance).where(
            CalendarHistoryProvenance.token == uuid.UUID(token),
        ))).scalar_one()
        if mismatch == "schema":
            provenance.physical_table = "another_schema.fin_cal"
        else:
            other = DataSource(model_id=ctx.model, project_connection_id=(await ctx.db.get(
                DataSource, ctx.source)).project_connection_id, source_type="postgresql",
                display_name="Other", config={}, default_schema=ctx.src)
            ctx.db.add(other)
            await ctx.db.flush()
            provenance.data_source_id = other.id
        await ctx.db.commit()
        before = await snapshot_model(ctx.model, ctx.db)
        before.pop("exported_at")
        with pytest.raises(HTTPException) as refused:
            await calendar_api.undo_auto_created_calendar(
                project_id=ctx.project, model_id=ctx.model, source_id=ctx.source,
                calendar_id=generated.id, body=calendar_api.CalendarUndoRequest(history_provenance=token),
                current_user=_USER,
            )
        assert refused.value.status_code == 409
        await ctx.db.rollback()
        after = await snapshot_model(ctx.model, ctx.db)
        after.pop("exported_at")
        assert after == before


async def _check_regeneration_reads_its_own_source_through_the_batch_api(run, first_source_has_calendar):
    """Bug-12061: real batch serialization/resolution and physical range/DDL.

    Only authorization and the source adapter are isolated. Two real databases
    contain the identical schema/table name on the owned PostgreSQL instance.
    """
    (introspect,) = import_service("query-router", "src.api.introspect")
    async with _lifecycle(run) as ctx:
        first_database = f"first_{uuid.uuid4().hex[:12]}"
        async with ctx.source_engine.connect() as conn:
            conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
            await conn.execute(text(f'CREATE DATABASE "{first_database}"'))
        first_engine = create_async_engine(make_url(_DB_URL).set(database=first_database))
        async with first_engine.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{ctx.src}"'))
            if first_source_has_calendar:
                await conn.execute(text(
                    f'CREATE TABLE {_q(ctx.calendar_name)} AS '
                    "SELECT d::date AS business_day FROM generate_series("
                    "'2025-01-01'::date, '2025-12-31'::date, '1 day') d"
                ))
        try:
            first = await ctx.db.get(DataSource, ctx.source)
            first_conn = await ctx.db.get(ProjectConnection, first.project_connection_id)
            first_conn.config = {"schema": ctx.src}
            second_conn = ProjectConnection(
                project_id=ctx.project, display_name="Second source", connection_type="postgresql",
                encrypted_credentials=b"x", config={"schema": ctx.src, "write_access": True},
            )
            ctx.db.add(second_conn)
            await ctx.db.flush()
            second = DataSource(
                model_id=ctx.model, project_connection_id=second_conn.id,
                source_type="postgresql", display_name="Second source", config={}, default_schema=ctx.src,
            )
            ctx.db.add(second)
            await ctx.db.flush()
            ctx.source = second.id
            ctx.source_ref.id = second.id
            await ctx.db.commit()
            registered = await _bind(ctx, date_column="business_day", year_column="fy_apr")
            cal = await _calendar(ctx)
            cal.table_name = "fin_cal"  # supported pre-qualification registration
            await ctx.db.commit()

            async def tenant_db(_tenant):
                yield ctx.db

            async def authorized_model(*_a, **_k):
                return await ctx.db.get(Model, ctx.model)

            async def source_sql(connection, sql, **_kwargs):
                engine = ctx.source_engine if connection.id == second_conn.id else first_engine
                async with engine.begin() as conn:
                    await conn.execute(text(f'SET LOCAL search_path TO "{connection.config["schema"]}"'))
                    result = await conn.execute(text(sql))
                    return [dict(row._mapping) for row in result], list(result.keys())

            requests = []

            async def handle(request):
                from shared.middleware.internal_bypass import INTERNAL_BYPASS_HEADER, is_internal_request_header

                assert is_internal_request_header(request.headers.get(INTERNAL_BYPASS_HEADER))
                payload = json.loads(request.content)
                requests.append(payload)
                result = await introspect.introspect_batch(
                    body=introspect.IntrospectBatchRequest(**payload),
                    current_user=_USER,
                )
                return httpx.Response(200, json=result.model_dump(mode="json"))

            client = httpx.AsyncClient
            with (
                patch.object(introspect, "get_tenant_db", new=tenant_db),
                patch.object(introspect, "load_authorized_model", new=authorized_model),
                patch.object(introspect, "execute_source_sql", new=source_sql),
                patch.object(hierarchies_api.httpx, "AsyncClient", new=lambda **kwargs: client(
                    transport=httpx.MockTransport(handle), **kwargs,
                )),
                patch.object(calendar_api, "_introspect_batch_via_router", new=_PRODUCTION_INTROSPECT_BATCH),
            ):
                response = await calendar_api.update_calendar(
                    **_route(ctx), calendar_id=registered.id,
                    body=calendar_api.CalendarUpdateRequest(fiscal_year_start_month=7, confirm_rebuild=True),
                    current_user=_USER,
                )
            assert not any("could not" in warning for warning in response.warnings)
            async with ctx.source_engine.connect() as conn:
                assert tuple((await conn.execute(text(
                    f'SELECT MIN(date_key), MAX(date_key), COUNT(*) FROM {_q(ctx.calendar_name)}'
                ))).one()) == (date(2023, 1, 1), date(2025, 12, 31), 1096)
            # ctx.source holds the second source's id; the ORM row is expired by
            # the shared session's check-phase rollback (Bug-13236).
            assert requests and all(item["source_id"] == str(ctx.source) for item in requests)
        finally:
            await first_engine.dispose()
            async with ctx.source_engine.connect() as conn:
                conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
                await conn.execute(text(f'DROP DATABASE "{first_database}"'))


async def _check_bound_calendar_rebuild_requires_explicit_confirmation_before_any_change(run, entry):
    """Bug-11765: every entry preserves the modeller's actual table until consent."""
    async with _lifecycle(run) as ctx:
        mappings = dict(date_column="business_day", year_column="fy_apr", month_column="per_apr")
        registered = await _bind(ctx, **mappings)
        async with ctx.source_engine.begin() as conn:
            await conn.execute(text(f'ALTER TABLE {_q(ctx.calendar_name)} ADD COLUMN owner_note text DEFAULT \'keep\''))
            await conn.execute(text(f'CREATE UNIQUE INDEX owner_dates ON {_q(ctx.calendar_name)} (business_day)'))

        async def physical_state():
            async with ctx.source_engine.connect() as conn:
                oid = (await conn.execute(text("SELECT to_regclass(:name)::oid"), {"name": ctx.calendar_name})).scalar_one()
                rows = (await conn.execute(text(
                    f'SELECT jsonb_agg(to_jsonb(c) ORDER BY business_day) FROM {_q(ctx.calendar_name)} c'
                ))).scalar_one()
                indexes = (await conn.execute(text(
                    "SELECT indexdef FROM pg_indexes WHERE schemaname=:schema AND tablename='fin_cal' ORDER BY indexname"
                ), {"schema": ctx.src})).scalars().all()
                return oid, rows, indexes

        before_physical = await physical_state()
        before_metadata = await snapshot_model(ctx.model, ctx.db)
        before_metadata.pop("exported_at")

        async def submit(confirmed=False):
            consent = {"confirm_rebuild": True} if confirmed else {}
            if entry == "generate":
                return await calendar_api.auto_create_calendar(
                    project_id=ctx.project, model_id=ctx.model, source_id=ctx.source,
                    body=calendar_api.CalendarAutoCreateRequest(
                        table_name=ctx.calendar_name, start_date=date(2024, 1, 1),
                        end_date=date(2024, 12, 31), calendar_type="fiscal",
                        fiscal_year_start_month=4, **consent,
                    ), current_user=_USER,
                )
            change = ({"calendar_type": "standard", "fiscal_year_start_month": 1}
                      if entry.endswith("type") else {"fiscal_year_start_month": 7})
            if entry.startswith("update"):
                return await calendar_api.update_calendar(
                    **_route(ctx), calendar_id=registered.id,
                    body=calendar_api.CalendarUpdateRequest(**change, **consent), current_user=_USER,
                )
            return await _bind(ctx, **mappings, **change, **consent)

        with pytest.raises(HTTPException) as refused:
            await submit()
        assert refused.value.status_code == 409
        assert refused.value.detail["code"] == "CALENDAR_REBUILD_CONFIRMATION_REQUIRED"
        assert refused.value.detail["table_name"] == ctx.calendar_name
        assert "extra columns" in refused.value.detail["message"].lower()
        assert "rows" in refused.value.detail["message"]
        await ctx.db.rollback()
        assert await physical_state() == before_physical
        after_metadata = await snapshot_model(ctx.model, ctx.db)
        after_metadata.pop("exported_at")
        assert after_metadata == before_metadata

        response = await submit(confirmed=True)
        assert response.id == registered.id
        assert response.table_name == ctx.calendar_name
        assert response.date_column == "date_key"
        assert response.year_column == "year_no"
        assert "confirm_rebuild" not in await snapshot_model(ctx.model, ctx.db)
        async with ctx.source_engine.connect() as conn:
            rows = (await conn.execute(text(
                f'SELECT MIN(date_key), MAX(date_key), COUNT(*) FROM {_q(ctx.calendar_name)}'
            ))).one()
            expected = ((date(2024, 1, 1), date(2024, 12, 31), 366) if entry == "generate"
                        else (date(2023, 1, 1), date(2025, 12, 31), 1096))
            assert tuple(rows) == expected
            tables = (await conn.execute(text(
                "SELECT table_name FROM information_schema.tables WHERE table_schema=:schema ORDER BY table_name"
            ), {"schema": ctx.src})).scalars().all()
            assert tables == ["fin_cal", "sales"]  # no replacement table or rebind
            assert (await conn.execute(text(
                "SELECT COUNT(*) FROM information_schema.columns WHERE table_schema=:schema "
                "AND table_name='fin_cal' AND column_name='owner_note'"
            ), {"schema": ctx.src})).scalar_one() == 0


async def _calendar(ctx) -> CalendarTable:
    ctx.db.expire_all()
    return (await ctx.db.execute(select(CalendarTable))).scalar_one()


async def _check_partial_type_update_to_standard_regenerates_gregorian_periods(run, extra_fields):
    """Bug-11966: a partial PUT must not retain the previous fiscal offset."""
    async with _lifecycle(run) as ctx:
        generated = await _generate(ctx, fiscal_year_start_month=4)

        async def periods():
            async with ctx.source_engine.connect() as conn:
                rows = await conn.execute(text(
                    f'SELECT date_key, year_no, quarter_no FROM "{ctx.src}".fin_cal '
                    "WHERE date_key IN ('2024-03-31', '2024-04-01') ORDER BY date_key"
                ))
                return [tuple(row) for row in rows]

        assert await periods() == [(date(2024, 3, 31), 2023, 4), (date(2024, 4, 1), 2024, 1)]
        response = await calendar_api.update_calendar(
            **_route(ctx), calendar_id=generated.id,
            body=calendar_api.CalendarUpdateRequest(calendar_type="standard", **extra_fields),
            current_user=_USER,
        )
        assert response.id == generated.id
        assert response.calendar_type == "standard"
        assert response.fiscal_year_start_month == 1
        assert response.table_name == ctx.calendar_name
        assert await periods() == [(date(2024, 3, 31), 2024, 1), (date(2024, 4, 1), 2024, 2)]
        assert sum("live reports" in warning.lower() for warning in response.warnings) == 1

        unchanged = await calendar_api.update_calendar(
            **_route(ctx), calendar_id=generated.id,
            body=calendar_api.CalendarUpdateRequest(calendar_type="standard"), current_user=_USER,
        )
        assert unchanged.fiscal_year_start_month == 1
        assert unchanged.warnings == []


async def _source_rows(ctx, sql: str) -> dict:
    async with ctx.source_engine.connect() as conn:
        if schema := ctx.connection.config.get("schema"):
            await conn.execute(text(f"SET LOCAL search_path TO {_q(schema)}, public"))
        return {row[0]: row[1] for row in (await conn.execute(text(sql))).all()}


async def _source_totals(ctx) -> dict:
    """Totals by fiscal year through the registration's declared columns."""
    cal = await _calendar(ctx)
    return await _source_rows(ctx, (
        f'SELECT c."{cal.year_column}", SUM(f.amount) FROM "{ctx.src}".sales f '
        f'JOIN {_q(cal.table_name)} c ON f.sale_date = c."{cal.date_column}" GROUP BY 1'
    ))


async def _hierarchy(ctx) -> HierarchyDefinition:
    ctx.db.expire_all()
    return (await ctx.db.execute(select(HierarchyDefinition))).scalar_one()


async def _year_level(ctx) -> HierarchyLevel:
    hierarchy = await _hierarchy(ctx)
    return (await ctx.db.execute(select(HierarchyLevel).where(
        HierarchyLevel.hierarchy_id == hierarchy.id, HierarchyLevel.time_unit == "year",
    ))).scalar_one()


async def _model_sql(ctx) -> str:
    """Fiscal-year totals as the generated hierarchy's metadata defines them."""
    db = ctx.db
    agg = await _aggregate_or_none(ctx)
    grain = agg.grain[0] if agg is not None else None
    level = await _year_level(ctx)
    key = await db.get(ModelColumn, level.key_attribute_id)
    alias = await db.get(ModelTable, key.model_table_id)
    join = (await db.execute(select(Join).where(Join.right_table_id == alias.id))).scalar_one()
    fact_date = await db.get(ModelColumn, join.left_column_id)
    alias_date = await db.get(ModelColumn, join.right_column_id)
    caption_id = (await db.execute(select(HierarchyLevelAttribute.attribute_id).where(
        HierarchyLevelAttribute.level_id == level.id, HierarchyLevelAttribute.role == "display",
    ))).scalar_one_or_none()
    caption = f'MIN(a."{(await db.get(ModelColumn, caption_id)).column_name}")' if caption_id else "NULL"
    if grain is not None:
        # The year dimension the aggregate is grained on serves the same column.
        dimension = (await db.execute(
            select(Dimension).where(Dimension.name == grain)
        )).scalar_one()
        assert dimension.source_column_id == key.id
    return (
        f'SELECT a."{key.column_name}" AS fiscal_year, SUM(f.amount) AS total, {caption} AS caption '
        f'FROM "{ctx.src}".sales f JOIN {_q(alias.physical_name)} a '
        f'ON f."{fact_date.column_name}" = a."{alias_date.column_name}" GROUP BY 1'
    )


async def _aggregate_or_none(ctx):
    ctx.db.expire_all()
    return (await ctx.db.execute(select(AggregateDefinition))).scalar_one_or_none()


async def _build_aggregate(ctx) -> None:
    """Build (or refresh) the fiscal-year aggregate and mark it servable."""
    sql = await _model_sql(ctx)
    async with ctx.source_engine.begin() as conn:
        await conn.execute(text(f'DROP TABLE IF EXISTS "{ctx.src}".agg_fy'))
        await conn.execute(text(f'CREATE TABLE "{ctx.src}".agg_fy AS {sql}'))
    agg = await _aggregate_or_none(ctx)
    if agg is None:
        level = await _year_level(ctx)
        year_dimension = (await ctx.db.execute(select(Dimension).where(
            Dimension.source_column_id == level.key_attribute_id
        ))).scalar_one()
        agg = AggregateDefinition(
            model_id=ctx.model, target_id=ctx.target, physical_table_name="agg_fy",
            target_schema=ctx.src, status="fresh", grain=[year_dimension.name],
        )
        ctx.db.add(agg)
    agg.status, agg.refresh_prior_status = "fresh", None
    await ctx.db.commit()


async def _accelerated_totals(ctx) -> dict:
    agg = await _aggregate_or_none(ctx)
    if agg is not None and agg.status == "fresh":
        return await _source_rows(ctx, f'SELECT fiscal_year, total FROM "{ctx.src}".agg_fy')
    return await _source_rows(ctx, await _model_sql(ctx))


async def _assert_totals_agree(ctx, step: str) -> None:
    source = await _source_totals(ctx)
    assert len(source) > 1, step
    assert await _accelerated_totals(ctx) == source, step


async def _check_shared_date_and_day_roles_keep_separate_reference_ids(run, entry):
    """Bug-12062: Day edits and Generate preserve each declared role and totals."""
    async with _lifecycle(run) as ctx:
        async with ctx.source_engine.begin() as conn:
            await conn.execute(text(
                f'ALTER TABLE {_q(ctx.calendar_name)} ADD COLUMN day_no integer'
            ))
            await conn.execute(text(
                f'UPDATE {_q(ctx.calendar_name)} SET day_no = EXTRACT(DAY FROM business_day)'
            ))
        registered = await _bind(ctx, date_column="business_day", year_column="fy_apr",
                                 month_column="per_apr", day_column="day_no")
        spine = (await ctx.db.execute(select(ModelTable).where(
            ModelTable.table_type == "calendar",
        ))).scalar_one()
        await hierarchies_api.batch_create_date_hierarchies(
            project_id=ctx.project, model_id=ctx.model,
            body=HierarchyBatchDateRequest(calendar_table_id=spine.id), current_user=_USER,
        )
        hierarchy = await _hierarchy(ctx)
        hierarchy_id = hierarchy.id
        day_level = (await ctx.db.execute(select(HierarchyLevel).where(
            HierarchyLevel.hierarchy_id == hierarchy.id, HierarchyLevel.time_unit == "day",
        ))).scalar_one()
        day_id = day_level.id
        companion = (await ctx.db.execute(select(Dimension).where(
            Dimension.source_column_id == day_level.key_attribute_id, Dimension.time_grain == "day",
        ))).scalar_one()
        companion_id = companion.id
        join = (await ctx.db.execute(select(Join))).scalar_one()
        join_id, date_id = join.id, join.right_column_id
        date_config = dict(hierarchy.date_config)

        async def edit_day(column):
            return await calendar_api.update_calendar(
                **_route(ctx), calendar_id=registered.id,
                body=calendar_api.CalendarUpdateRequest(day_column=column), current_user=_USER,
            )

        await edit_day("business_day")
        remapped_level = await ctx.db.get(HierarchyLevel, day_id)
        remapped_key = remapped_level.key_attribute_id
        assert remapped_key != date_id
        assert (await ctx.db.get(Dimension, companion_id)).user_defined_attribute_id == remapped_key
        assert (await ctx.db.get(Join, join_id)).right_column_id == date_id
        remapped_config = {
            **date_config, "generated_level_keys": [
                {**key, "key_attribute_id": str(remapped_key), "key_attribute_source": "user_defined_attribute"}
                if key["id"] == str(day_id) else key
                for key in date_config["generated_level_keys"]
            ],
        }
        assert (await _hierarchy(ctx)).date_config == remapped_config
        await _assert_totals_agree(ctx, "Date and Day temporarily share a date column")
        if entry == "day_edit":
            await edit_day("day_no")
            expected_date, expected_day = "business_day", "day_no"
        else:
            generated = await _generate(ctx, 4, confirm_rebuild=True)
            history = (await ctx.db.execute(select(CalendarHistoryProvenance).where(
                CalendarHistoryProvenance.token == uuid.UUID(generated.history_provenance["token"]),
            ))).scalar_one().generated_metadata
            day_history = next(row for row in history["hierarchy_level_keys"] if row["id"] == str(day_id))
            assert day_history["key_attribute_id"] == str(remapped_key)
            assert day_history["day_calculation"]["column_id"] == str(date_id)
            assert history["join_right_columns"] == [{"id": str(join_id), "right_column_id": str(date_id)}]
            assert history["hierarchy_date_configs"] == [{"id": str(hierarchy_id), "date_config": remapped_config}]
            expected_date, expected_day = "date_key", "day_no"
        ctx.db.expire_all()
        hierarchy = await ctx.db.get(HierarchyDefinition, hierarchy_id)
        join = await ctx.db.get(Join, join_id)
        day_level = await ctx.db.get(HierarchyLevel, day_id)
        companion = await ctx.db.get(Dimension, companion_id)
        assert (await ctx.db.get(ModelColumn, join.right_column_id)).column_name == expected_date
        assert (await ctx.db.get(ModelColumn, uuid.UUID(hierarchy.date_config["source_attribute_id"]))).column_name == expected_date
        assert companion.user_defined_attribute_id == day_level.key_attribute_id == remapped_key
        day_input = (await ctx.db.execute(
            select(ModelColumn.column_name).join(UserDefinedAttributeColumnRef)
            .where(UserDefinedAttributeColumnRef.attribute_id == remapped_key)
        )).scalar_one()
        assert day_input == expected_day
        if entry == "day_edit":
            assert join.right_column_id == date_id
            assert hierarchy.date_config == remapped_config
        await _assert_totals_agree(ctx, entry)


async def _check_fiscal_calendar_lifecycle_keeps_accelerated_totals_equal_to_source(run):
    async with _lifecycle(run) as ctx:
        # 1. Bind a fiscal calendar, build its hierarchy and an aggregate.
        await _bind(
            ctx, date_column="business_day", year_column="fy_apr",
            month_column="per_apr", year_caption_column="fy_caption",
        )
        spine = (await ctx.db.execute(select(ModelTable).where(
            ModelTable.table_type == "calendar"
        ))).scalar_one()
        created = await hierarchies_api.batch_create_date_hierarchies(
            project_id=ctx.project, model_id=ctx.model,
            body=HierarchyBatchDateRequest(calendar_table_id=spine.id),
            current_user=_USER,
        )
        assert created.created_hierarchies == 1
        await _build_aggregate(ctx)
        await _assert_totals_agree(ctx, "bound April calendar")

        # 2. Bind existing again with another year column, same type and
        # start (Bug-11687, Bug-11688): levels are re-keyed, aggregates are
        # invalidated, and nothing is rebuilt.
        rebound = await _bind(
            ctx, date_column="business_day", year_column="fiscal_year_apr",
            month_column="per_apr", year_caption_column="fy_caption",
        )
        assert rebound.warnings == []
        assert (await _calendar(ctx)).autocreated is False
        key = await ctx.db.get(ModelColumn, (await _year_level(ctx)).key_attribute_id)
        assert key.column_name == "fiscal_year_apr"
        assert (await _aggregate_or_none(ctx)).status != "fresh"
        await _assert_totals_agree(ctx, "re-bound year column, aggregate not yet rebuilt")
        await _build_aggregate(ctx)
        await _assert_totals_agree(ctx, "re-bound year column, aggregate rebuilt")

        # 3. A new fiscal start on the bound calendar is accepted and triggers
        # Generate (Bug-11691, owner correction 17 Oct): the source table is
        # rebuilt for July with the generated column names, and the modeller
        # is warned until the mapping is redone. Levels and captions follow
        # the generated columns (Bug-11690).
        cal = await _calendar(ctx)
        edited = await calendar_api.update_calendar(
            **_route(ctx), calendar_id=cal.id,
            body=calendar_api.CalendarUpdateRequest(fiscal_year_start_month=7, confirm_rebuild=True),
            current_user=_USER,
        )
        assert edited.fiscal_year_start_month == 7
        assert len(edited.warnings) == 1
        assert "Generate rebuilt" in edited.warnings[0]
        assert "until the mapping is redone" in edited.warnings[0]
        cal = await _calendar(ctx)
        assert (cal.year_column, cal.autocreated) == ("year_no", True)
        assert (await _source_rows(ctx, (
            f'SELECT year_no, MIN(date_key) FROM "{ctx.src}".fin_cal GROUP BY 1'
        )))[2023] == date(2023, 7, 1)
        assert (await _hierarchy(ctx)).fiscal_year_start_month == 7
        level = await _year_level(ctx)
        caption = (await ctx.db.execute(select(ModelColumn.column_name).join(
            HierarchyLevelAttribute, HierarchyLevelAttribute.attribute_id == ModelColumn.id,
        ).where(HierarchyLevelAttribute.level_id == level.id))).scalars().all()
        assert caption == ["year_label"]
        assert (await _aggregate_or_none(ctx)).status != "fresh"
        await _assert_totals_agree(ctx, "bound calendar with a new fiscal start, regenerated")

        # 4. Generate with another start month warns the same way.
        generated = await _generate(ctx, fiscal_year_start_month=4)
        assert len(generated.warnings) == 1
        assert "from 7 to 4" in generated.warnings[0]
        assert "until the mapping is redone" in generated.warnings[0]
        assert (await _calendar(ctx)).year_column == "year_no"
        assert (await _hierarchy(ctx)).fiscal_year_start_month == 4
        await _assert_totals_agree(ctx, "generated April calendar, aggregate not yet rebuilt")
        await _build_aggregate(ctx)
        await _assert_totals_agree(ctx, "generated April calendar, aggregate rebuilt")

        # 5. Bind the generated table again: it stays generated (Bug-11691).
        generated_columns = dict(
            date_column="date_key", year_column="year_no", half_column="half_no",
            quarter_column="quarter_no", month_column=generated.month_column,
            week_column="week_no", day_column="day_no", year_caption_column="year_label",
        )
        rebound = await _bind(ctx, **generated_columns)
        assert rebound.warnings == []
        assert (await _calendar(ctx)).autocreated is True
        assert (await _aggregate_or_none(ctx)).status == "fresh"  # nothing changed

        # A deployed snapshot may keep using this same physical table. The
        # owner permits its regeneration; the change warning explains the
        # immediate live-report impact rather than adding a deployment gate.
        version = ModelVersion(
            model_id=ctx.model, version_number=1,
            snapshot_json=await snapshot_model(ctx.model, ctx.db), created_by="test",
        )
        ctx.db.add(version)
        await ctx.db.flush()
        model = await ctx.db.get(Model, ctx.model)
        model.deployed_version_id = version.id
        await ctx.db.commit()
        deployed_version_id, deployed_snapshot = version.id, version.snapshot_json
        calendar_id = rebound.id
        with pytest.raises(HTTPException) as protected:
            await _generate(ctx, 1)
        assert protected.value.detail["code"] == "CALENDAR_PUBLISHED_STORAGE_IN_USE"
        await ctx.db.rollback()
        (await ctx.db.get(Model, ctx.model)).deployed_version_id = None
        await ctx.db.commit()

        # 6. A new fiscal start on the generated table, by edit and by
        # re-bind, triggers Generate for the new month over the same dates.
        cal = await _calendar(ctx)
        edited = await calendar_api.update_calendar(
            **_route(ctx), calendar_id=cal.id,
            body=calendar_api.CalendarUpdateRequest(fiscal_year_start_month=1),
            current_user=_USER,
        )
        assert len(edited.warnings) == 1 and "Generate rebuilt" in edited.warnings[0]
        assert edited.warnings[0].count("live reports on the deployed model") == 1
        assert "straight away" in edited.warnings[0]
        assert "modeller's and operations' responsibility" in edited.warnings[0]
        assert (await _calendar(ctx)).fiscal_year_start_month == 1
        assert (await _hierarchy(ctx)).fiscal_year_start_month == 1
        assert (await _aggregate_or_none(ctx)).status != "fresh"
        assert await _source_rows(ctx, (
            f'SELECT year_no, COUNT(*) FROM "{ctx.src}".fin_cal GROUP BY 1'
        )) == {2023: 365, 2024: 366, 2025: 365}  # January years, same date range
        await _assert_totals_agree(ctx, "generated calendar edited to a January start")
        unchanged = await calendar_api.update_calendar(
            **_route(ctx), calendar_id=calendar_id,
            body=calendar_api.CalendarUpdateRequest(fiscal_year_start_month=1),
            current_user=_USER,
        )
        assert unchanged.warnings == []
        unchanged = await _generate(ctx, fiscal_year_start_month=1)
        assert unchanged.warnings == []
        assert unchanged.id == calendar_id
        assert unchanged.table_name == ctx.calendar_name
        ctx.db.expire_all()
        assert (await ctx.db.get(Model, ctx.model)).deployed_version_id is None
        assert (await ctx.db.get(ModelVersion, deployed_version_id)).snapshot_json == deployed_snapshot
        await _build_aggregate(ctx)
        await _assert_totals_agree(ctx, "January calendar, aggregate rebuilt")

        rebound = await _bind(ctx, **{**generated_columns, "fiscal_year_start_month": 7})
        assert len(rebound.warnings) == 1 and "Generate rebuilt" in rebound.warnings[0]
        assert rebound.warnings[0].count("live reports on the deployed model") == 1
        assert (await _calendar(ctx)).fiscal_year_start_month == 7
        assert (await _hierarchy(ctx)).fiscal_year_start_month == 7
        assert (await _aggregate_or_none(ctx)).status != "fresh"
        assert (await _source_rows(ctx, (
            f'SELECT year_no, MIN(date_key) FROM "{ctx.src}".fin_cal GROUP BY 1'
        )))[2023] == date(2023, 7, 1)
        await _assert_totals_agree(ctx, "generated calendar re-bound with a July start")

        # 6b. A type change on the generated table (to Gregorian: standard with
        # a January start) triggers Generate for the new type (Bug-11689):
        # Gregorian years over the same dates, and a warning
        # for the hierarchy still built for the fiscal type. Back to fiscal
        # regenerates July years and clears the hierarchy warning.
        cal = await _calendar(ctx)
        edited = await calendar_api.update_calendar(
            **_route(ctx), calendar_id=cal.id,
            body=calendar_api.CalendarUpdateRequest(calendar_type="standard", fiscal_year_start_month=1),
            current_user=_USER,
        )
        assert len(edited.warnings) == 2
        assert "Generate rebuilt" in edited.warnings[0]
        assert sum(w.count("live reports on the deployed model") for w in edited.warnings) == 1
        assert "built for the calendar type 'fiscal'" in edited.warnings[1]
        assert (await _calendar(ctx)).calendar_type == "standard"
        assert (await _calendar(ctx)).autocreated is True
        assert (await _aggregate_or_none(ctx)).status != "fresh"
        assert await _source_rows(ctx, (
            f'SELECT year_no, MIN(date_key) FROM "{ctx.src}".fin_cal GROUP BY 1'
        )) == {2023: date(2023, 1, 1), 2024: date(2024, 1, 1), 2025: date(2025, 1, 1)}
        await _assert_totals_agree(ctx, "generated calendar changed to standard")
        edited = await calendar_api.update_calendar(
            **_route(ctx), calendar_id=(await _calendar(ctx)).id,
            body=calendar_api.CalendarUpdateRequest(calendar_type="fiscal", fiscal_year_start_month=7),
            current_user=_USER,
        )
        assert len(edited.warnings) == 1 and "Generate rebuilt" in edited.warnings[0]
        assert (await _source_rows(ctx, (
            f'SELECT year_no, MIN(date_key) FROM "{ctx.src}".fin_cal GROUP BY 1'
        )))[2023] == date(2023, 7, 1)
        await _assert_totals_agree(ctx, "generated calendar changed back to fiscal")

        # 7. F1: without DDL rights the edit fails closed, retaining July
        # semantics in both the source and model.
        ctx.connection.config["write_access"] = False
        cal = await _calendar(ctx)
        with pytest.raises(HTTPException) as refused:
            await calendar_api.update_calendar(
                **_route(ctx), calendar_id=cal.id,
                body=calendar_api.CalendarUpdateRequest(fiscal_year_start_month=4),
                current_user=_USER,
            )
        assert refused.value.status_code == 501
        await ctx.db.rollback()
        assert (await _calendar(ctx)).fiscal_year_start_month == 7
        assert (await _source_rows(ctx, (
            f'SELECT year_no, MIN(date_key) FROM "{ctx.src}".fin_cal GROUP BY 1'
        )))[2023] == date(2023, 7, 1)
        await _assert_totals_agree(ctx, "fiscal start preserved without DDL rights")


async def _check_type_change_on_a_bound_calendar_triggers_generate(run):
    """Bug-11689 (owner correction 17 Oct): a type-changing re-bind of a bound
    table triggers Generate and warns until the mapping is redone. The
    hierarchy built for the old type is named and reported by Hierarchy Health
    until the type is changed back."""
    async with _lifecycle(run) as ctx:
        await _bind(ctx, date_column="business_day", year_column="fy_apr", month_column="per_apr")
        spine = (await ctx.db.execute(select(ModelTable).where(
            ModelTable.table_type == "calendar"
        ))).scalar_one()
        await hierarchies_api.batch_create_date_hierarchies(
            project_id=ctx.project, model_id=ctx.model,
            body=HierarchyBatchDateRequest(calendar_table_id=spine.id),
            current_user=_USER,
        )
        await _build_aggregate(ctx)

        rebound = await _bind(
            ctx, calendar_type="standard", fiscal_year_start_month=1, confirm_rebuild=True,
            date_column="business_day", year_column="fy_apr", month_column="per_apr",
        )
        assert len(rebound.warnings) == 2
        assert "from 'fiscal' to 'standard'" in rebound.warnings[0]
        assert "Generate rebuilt" in rebound.warnings[0]
        assert "until the mapping is redone" in rebound.warnings[0]
        assert "built for the calendar type 'fiscal'" in rebound.warnings[1]
        cal = await _calendar(ctx)
        assert (cal.calendar_type, cal.year_column, cal.autocreated) == ("standard", "year_no", True)
        assert await _source_rows(ctx, (
            f'SELECT year_no, MIN(date_key) FROM "{ctx.src}".fin_cal GROUP BY 1'
        )) == {2023: date(2023, 1, 1), 2024: date(2024, 1, 1), 2025: date(2025, 1, 1)}
        hierarchy = await _hierarchy(ctx)
        assert hierarchy.calendar_type == "fiscal"  # not converted
        assert "calendar_type_mismatch" in {
            issue["issue_type"] for issue in await _check_hierarchy_health(ctx.db, hierarchy)
        }
        assert (await _aggregate_or_none(ctx)).status != "fresh"
        await _assert_totals_agree(ctx, "bound calendar re-bound as standard")

        generated = await _generate(ctx, fiscal_year_start_month=4)
        assert "from 'standard' to 'fiscal'" in generated.warnings[0]
        assert "calendar_type_mismatch" not in {
            issue["issue_type"] for issue in await _check_hierarchy_health(ctx.db, await _hierarchy(ctx))
        }
        await _assert_totals_agree(ctx, "calendar generated as fiscal again")


async def _check_generate_refuses_to_drop_a_column_a_modeller_uses(run):
    """Bug-11698: Generate never silently breaks a hand-built field."""
    async with _lifecycle(run) as ctx:
        await _bind(ctx, date_column="business_day", year_column="fy_apr")
        spine_year = (await ctx.db.execute(select(ModelColumn).join(
            ModelTable, ModelTable.id == ModelColumn.model_table_id,
        ).where(ModelTable.table_type == "calendar", ModelColumn.column_name == "fy_apr"))).scalar_one()
        ctx.db.add(Dimension(
            model_id=ctx.model, name="april_year", source_column_id=spine_year.id,
        ))
        await ctx.db.commit()
        with pytest.raises(HTTPException) as refused:
            await _generate(ctx, fiscal_year_start_month=4, confirm_rebuild=True)
        assert refused.value.status_code == 409
        assert "april_year" in refused.value.detail
        await ctx.db.rollback()
        assert (await _calendar(ctx)).year_column == "fy_apr"
        async with ctx.source_engine.connect() as conn:  # no DDL ran
            assert (await conn.execute(text(
                f'SELECT COUNT(fy_apr) FROM "{ctx.src}".fin_cal'
            ))).scalar() > 0


async def _generate_with_date_hierarchy(ctx, calendar_type="fiscal"):
    await _generate(ctx, fiscal_year_start_month=4, calendar_type=calendar_type)
    spine = (await ctx.db.execute(select(ModelTable).where(
        ModelTable.model_id == ctx.model, ModelTable.table_type == "calendar",
    ))).scalar_one()
    fact_date = (await ctx.db.execute(select(ModelColumn).where(
        ModelColumn.model_table_id == ctx.fact_id, ModelColumn.column_name == "sale_date",
    ))).scalar_one()
    await hierarchies_api.batch_create_date_hierarchies(
        project_id=ctx.project, model_id=ctx.model,
        body=HierarchyBatchDateRequest(calendar_table_id=spine.id, column_ids=[fact_date.id]),
        current_user=_USER,
    )
    return await _hierarchy(ctx)


async def _use_legacy_fiscal_month_storage(ctx):
    """Give the generated calendar the physical and model shape with one month column."""
    calendar = await _calendar(ctx)
    period_column = calendar.month_column
    await calendar_api.update_calendar(
        **_route(ctx), calendar_id=calendar.id, current_user=_USER,
        body=calendar_api.CalendarUpdateRequest(month_column="month_no"),
    )
    calendar_tables = select(ModelTable.id).where(ModelTable.calendar_table_id == calendar.id)
    await ctx.db.execute(delete(ModelColumn).where(
        ModelColumn.model_table_id.in_(calendar_tables), ModelColumn.column_name == period_column,
    ))
    await ctx.db.commit()
    async with ctx.source_engine.begin() as source:
        await source.execute(text(
            f"ALTER TABLE {_q(ctx.calendar_name)} DROP COLUMN {_q(period_column)}"
        ))


async def _check_generated_fiscal_period_matches_expression_after_legacy_calendar_rebuild(run):
    async with _lifecycle(run) as ctx:
        registration = await _generate(ctx, 4)
        calendar = await ctx.db.get(CalendarTable, registration.id)
        spine = (await ctx.db.execute(select(ModelTable).where(
            ModelTable.calendar_table_id == calendar.id,
        ))).scalar_one()
        spine_id = spine.id
        fact_date = (await ctx.db.execute(select(ModelColumn).where(
            ModelColumn.model_table_id == ctx.fact_id, ModelColumn.column_name == "sale_date",
        ))).scalar_one()
        fact_date_id = fact_date.id
        assert calendar.month_column != "month_no"
        await _use_legacy_fiscal_month_storage(ctx)

        body = HierarchyBatchDateRequest(
            calendar_table_id=spine_id, column_ids=[fact_date_id],
        )
        with pytest.raises(HTTPException) as refused:
            await hierarchies_api.batch_create_date_hierarchies(
                project_id=ctx.project, model_id=ctx.model, body=body, current_user=_USER,
            )
        assert refused.value.status_code == 422
        await ctx.db.rollback()

        rebuilt = await _generate(ctx, 4)
        assert rebuilt.id == registration.id
        batch = await hierarchies_api.batch_create_date_hierarchies(
            project_id=ctx.project, model_id=ctx.model, body=body, current_user=_USER,
        )
        assert batch.created_hierarchies == 1
        table_hierarchy = await _hierarchy(ctx)
        table_month = (await ctx.db.execute(select(HierarchyLevel).where(
            HierarchyLevel.hierarchy_id == table_hierarchy.id, HierarchyLevel.time_unit == "month",
        ))).scalar_one()
        stored_column = await ctx.db.get(ModelColumn, table_month.key_attribute_id)
        expression_hierarchy = await hierarchies_api.generate_date_hierarchy(
            project_id=ctx.project, model_id=ctx.model, current_user=_USER,
            body=HierarchyGenerateDateRequest(
                name="Fiscal date expression", source_attribute_id=fact_date_id,
                source_attribute_source="physical_column", template="y_m_d",
                calendar_type="fiscal", fiscal_year_start_month=4,
            ),
        )
        expression_month = next(level for level in expression_hierarchy.hierarchy.levels if level.time_unit == "month")
        attribute = await ctx.db.get(UserDefinedAttribute, expression_month.key_attribute.id)
        async with ctx.source_engine.connect() as source:
            stored_period = _q(stored_column.column_name)
            differences = (await source.execute(text(
                f"SELECT count(*) FROM (SELECT date_key AS sale_date, {stored_period} "
                f"FROM {_q(ctx.calendar_name)}) dates "
                f"WHERE ({attribute.expression}) IS DISTINCT FROM {stored_period}"
            ))).scalar_one()
            boundary = (await source.execute(text(
                f"SELECT month_no, {stored_period} FROM {_q(ctx.calendar_name)} "
                "WHERE date_key IN ('2025-03-31', '2025-04-01') ORDER BY date_key"
            ))).all()
        assert differences == 0
        assert boundary == [(3, 12), (4, 1)]


async def _check_batch_fiscal_hierarchy_uses_only_declared_period_columns(run, occurrence):
    async with _lifecycle(run) as ctx:
        async with ctx.source_engine.begin() as source:
            await source.execute(text(
                f"ALTER TABLE {_q(ctx.calendar_name)} ADD COLUMN half_no integer DEFAULT 9, "
                "ADD COLUMN week_no integer DEFAULT 12, "
                "ADD COLUMN business_day_label text, "
                "ADD COLUMN legacy_period integer GENERATED ALWAYS AS (EXTRACT(MONTH FROM business_day)) STORED, "
                "ADD COLUMN gregorian_year integer GENERATED ALWAYS AS (EXTRACT(YEAR FROM business_day)) STORED, "
                "ADD COLUMN gregorian_half integer GENERATED ALWAYS AS "
                "(CASE WHEN EXTRACT(MONTH FROM business_day) <= 6 THEN 1 ELSE 2 END) STORED, "
                "ADD COLUMN gregorian_quarter integer GENERATED ALWAYS AS (EXTRACT(QUARTER FROM business_day)) STORED, "
                "ADD COLUMN quarter_apr integer GENERATED ALWAYS AS (((per_apr - 1) / 3) + 1) STORED"
            ))
        valid = dict(date_column="business_day", year_column="fy_apr", quarter_column="quarter_apr",
                     month_column="per_apr", week_column="week_no", day_column="business_day")
        calendar = await _bind(ctx, **valid)
        spine = (await ctx.db.execute(select(ModelTable).where(ModelTable.table_type == "calendar"))).scalar_one()
        batch_body = HierarchyBatchDateRequest(calendar_table_id=spine.id)
        route = dict(project_id=ctx.project, model_id=ctx.model, current_user=_USER, body=batch_body)
        original_key = None
        original_join = None
        if occurrence != "new":
            date_id = await ctx.db.scalar(select(ModelColumn.id).where(
                ModelColumn.model_table_id == ctx.fact_id, ModelColumn.column_name == "sale_date",
            ))
            association = await calendar_api.associate_calendar(
                project_id=ctx.project, model_id=ctx.model, source_id=ctx.source,
                calendar_id=calendar.id, current_user=_USER,
                body=calendar_api.CalendarAssociationRequest(
                    source_column_id=date_id, create_alias=occurrence == "alias",
                ),
            )
            original_join = association.join_id
            original_key = (await ctx.db.get(Join, original_join)).right_column_id
        for slot, bad_column, period_column in [
            ("year_column", "gregorian_year", "per_apr"),
            ("half_column", "gregorian_half", "per_apr"),
            ("quarter_column", "gregorian_quarter", None),
            ("month_column", "legacy_period", "legacy_period"),
        ]:
            await _bind(ctx, **{**valid, "month_column": period_column, slot: bad_column})
            with pytest.raises(HTTPException) as refused:
                await hierarchies_api.batch_create_date_hierarchies(**route)
            assert refused.value.detail["field"] == "calendar_table_id"
            assert bad_column in refused.value.detail["message"]
            await ctx.db.rollback()
            assert (await ctx.db.execute(select(HierarchyDefinition.id))).scalars().all() == []

        spine_id = batch_body.calendar_table_id
        await _bind(ctx, **valid)
        with pytest.raises(HTTPException) as missing:
            await hierarchies_api.batch_create_date_hierarchies(**{
                **route, "body": HierarchyBatchDateRequest(calendar_table_id=spine_id, grain="y_h_q_m_d"),
            })
        assert missing.value.status_code == 422
        assert missing.value.detail["field"] == "grain"
        assert "Fiscal Half" in missing.value.detail["message"]
        await ctx.db.rollback()
        assert (await ctx.db.execute(select(HierarchyDefinition.id))).scalars().all() == []

        # A modeller may already have discovered the unmapped column on the spine.
        ctx.db.add(ModelColumn(model_table_id=spine_id, column_name="half_no", data_type="integer"))
        await ctx.db.commit()

        result = await hierarchies_api.batch_create_date_hierarchies(**route)
        assert (result.created_hierarchies, result.created_aliases) == (1, int(occurrence == "new"))
        join = (await ctx.db.scalars(select(Join).where(Join.left_table_id == ctx.fact_id))).one()
        if original_join is not None:
            assert (join.id, join.right_column_id) == (original_join, original_key)
        join_id, join_table_id, join_column_id = join.id, join.right_table_id, join.right_column_id
        occurrence_columns = (await ctx.db.scalars(select(ModelColumn.column_name).where(
            ModelColumn.model_table_id == join.right_table_id,
        ))).all()
        assert occurrence_columns.count("business_day") == 1
        hierarchy = await _hierarchy(ctx)
        levels = await hierarchies_api._levels_for_hierarchy(ctx.db, hierarchy.id)
        assert [(level.ordinal, level.time_unit) for level in levels] == [
            (0, "year"), (1, "quarter"), (2, "month"), (3, "day"),
        ]
        assert levels[-1].key_attribute_source == "user_defined_attribute"
        columns = [
            (level.time_unit, (await ctx.db.get(ModelColumn, level.key_attribute_id)).column_name)
            for level in levels[:-1]
        ]
        assert columns == [("year", "fy_apr"), ("quarter", "quarter_apr"), ("month", "per_apr")]
        keys = ", ".join(_q(column) for _, column in columns)
        async with ctx.source_engine.connect() as source:
            assert (await source.execute(text(
                f"SELECT {keys} FROM {_q(ctx.calendar_name)} "
                "WHERE business_day IN (DATE '2025-03-31', DATE '2025-04-01') ORDER BY business_day"
            ))).all() == [(2024, 4, 12), (2025, 1, 1)]

        if occurrence != "canonical":
            assert join_table_id != spine_id
            await _check_fiscal_companion(
                ctx, spine_id, join_id, join_table_id, join_column_id, levels, valid,
            )
            await _check_companion_discovery(
                ctx, spine_id, join_table_id, join_id, calendar.id,
                via_drift=occurrence == "alias",
            )


async def _check_companion_discovery(ctx, spine_id, companion_id, join_id, calendar_id, *, via_drift):
    from shared.model_snapshot.rehydrator import RehydrationMode, rehydrate_into_live
    from shared.schema_drift.comparison import diff_schemas
    from shared.schema_drift.remediation import apply_remediation
    from src.api import table_attributes

    async with ctx.source_engine.begin() as source:
        await source.execute(text(f'ALTER TABLE "{ctx.src}".sales ADD COLUMN ship_date date'))
    ship_date = ModelColumn(model_table_id=ctx.fact_id, column_name="ship_date", data_type="date")
    ctx.db.add(ship_date)
    await ctx.db.flush()
    ship_id = ship_date.id
    await ctx.db.commit()
    association = await calendar_api.associate_calendar(
        project_id=ctx.project, model_id=ctx.model, source_id=ctx.source,
        calendar_id=calendar_id, current_user=_USER,
        body=calendar_api.CalendarAssociationRequest(source_column_id=ship_id, create_alias=True),
    )
    alias_id = association.created_alias_id
    assert alias_id and alias_id != companion_id

    async def bindings():
        joins = (await ctx.db.execute(select(
            Join.id, Join.left_column_id, Join.right_table_id, Join.right_column_id,
        ).where(Join.model_id == ctx.model))).all()
        assert {(row.id, row.right_table_id) for row in joins} == {
            (join_id, companion_id), (association.join_id, alias_id),
        }
        assert (await ctx.db.get(ModelTable, companion_id)).alias_of_table_id is None
        assert (await ctx.db.get(ModelTable, alias_id)).alias_of_table_id == spine_id
        keys = (await ctx.db.execute(select(HierarchyLevel.id, HierarchyLevel.key_attribute_id))).all()
        assert keys
        return set(joins), set(keys)

    name = "business_day_label"
    query = select(ModelColumn).where(ModelColumn.column_name == name)
    assert not (await ctx.db.scalars(query)).all()
    before = await bindings()

    async def discover():
        if via_drift:
            await acquire_model_definition_lock(ctx.db, ctx.model)
            companion = await ctx.db.get(ModelTable, companion_id)
            events = diff_schemas(companion, {}, {name: "text"}, set())
            ctx.db.add_all(events)
            await apply_remediation(ctx.model, events, ctx.db)
            await ctx.db.commit()
        else:
            with patch.object(table_attributes, "get_tenant_db", new=calendar_api.get_tenant_db):
                await table_attributes.sync_columns(
                    ctx.project, ctx.model, companion_id,
                    [table_attributes.ColumnSyncItem(column_name=name, data_type="text")], _USER,
                )
        ctx.db.expunge_all()

    async def identities():
        rows = (await ctx.db.scalars(query)).all()
        assert len(rows) == 3
        columns = {row.model_table_id: row for row in rows}
        original = columns[spine_id]
        assert original.alias_of_column_id is None
        assert columns[companion_id].alias_of_column_id == columns[alias_id].alias_of_column_id == original.id
        assert all(row.is_hidden is via_drift for row in rows)
        assert await bindings() == before
        return {table: row.id for table, row in columns.items()}

    await discover()
    first = await identities()
    await discover()
    assert await identities() == first

    # Repair an incomplete alias family even when the companion is already linked.
    await ctx.db.delete(await ctx.db.get(ModelColumn, first[alias_id]))
    await ctx.db.commit()
    await discover()
    repaired = await identities()
    assert all(repaired[key] == first[key] for key in (spine_id, companion_id))
    snapshot = await snapshot_model(ctx.model, ctx.db)
    await acquire_model_definition_lock(ctx.db, ctx.model)
    await rehydrate_into_live(ctx.model, snapshot, ctx.db, mode=RehydrationMode.RESTORE)
    await ctx.db.commit()
    ctx.db.expunge_all()
    assert await identities() == repaired

    # Exercise opposite sync directions in the generated and adopted fixtures.
    await acquire_model_definition_lock(ctx.db, ctx.model)
    sync_id = spine_id if via_drift else companion_id
    years = select(ModelColumn).where(
        ModelColumn.model_table_id.in_([spine_id, companion_id, alias_id]),
        ModelColumn.column_name == "fy_apr",
    )
    family = {col.model_table_id: col for col in (await ctx.db.scalars(years)).all()}
    assert set(family) == {spine_id, companion_id, alias_id}
    year_id = family[companion_id].id
    dimension = (await ctx.db.scalars(select(Dimension).where(
        Dimension.source_column_id == year_id,
    ))).one()
    dimension_id = dimension.id
    removed = "Source column 'fy_apr' no longer exists"
    dimension.is_invalid, dimension.invalid_reason = True, removed
    for col in family.values():
        col.drift_removed = True
    attribute = UserDefinedAttribute(
        model_id=ctx.model, table_id=companion_id, name="next_fiscal_year",
        expression='"fy_apr" + 1', output_data_type="integer",
        validated=False, validation_error=removed,
        column_refs=[UserDefinedAttributeColumnRef(column_id=year_id)],
    )
    ctx.db.add(attribute)
    await ctx.db.flush()
    attribute_id = attribute.id

    def identity(col):
        return col.id, col.model_table_id, col.alias_of_column_id, col.is_hidden

    expected = {identity(col) for col in family.values()}
    await ctx.db.commit()
    ctx.db.expunge_all()
    with patch.object(table_attributes, "get_tenant_db", new=calendar_api.get_tenant_db):
        for _ in range(2):
            await table_attributes.sync_columns(
                ctx.project, ctx.model, sync_id,
                [table_attributes.ColumnSyncItem(column_name="fy_apr", data_type="integer")], _USER,
                request=MagicMock(headers={"authorization": f"Bearer {_USER.raw_token}"}),
            )
            ctx.db.expunge_all()
            restored = (await ctx.db.scalars(years)).all()
            assert {identity(col) for col in restored} == expected
            assert all(not col.drift_removed and col.data_type == "integer" for col in restored)
            dimension = await ctx.db.get(Dimension, dimension_id)
            assert not dimension.is_invalid and dimension.invalid_reason is None, dimension.invalid_reason
            attribute = await ctx.db.get(UserDefinedAttribute, attribute_id)
            assert attribute.validated and attribute.validation_error is None
            assert await bindings() == before


async def _check_fiscal_companion(
    ctx, spine_id, join_id, table_id, date_key, levels, mappings,
):
    from shared.db.models import FactGroup, FactGroupTableBinding
    from shared.model_snapshot.rehydrator import RehydrationMode, rehydrate_into_live
    from src.api import table_attributes, tables

    keys = {level.id: level.key_attribute_id for level in levels}
    period_level_keys = {level.key_attribute_id for level in levels[:-1]}
    group = FactGroup(model_id=ctx.model, name="Facts", slug="facts")
    ctx.db.add(group)
    await ctx.db.flush()
    ctx.db.add_all([
        FactGroupTableBinding(fact_group_id=group.id, model_table_id=member)
        for member in (ctx.fact_id, table_id)
    ])
    await ctx.db.commit()

    async def linked_columns():
        rows = (await ctx.db.scalars(select(ModelColumn).where(
            ModelColumn.model_table_id.in_([spine_id, table_id]),
        ))).all()
        originals = {c.column_name: c.id for c in rows if c.model_table_id == spine_id}
        copies = {c.column_name: c for c in rows if c.model_table_id == table_id}
        assert copies["business_day"].id == date_key
        assert all(c.alias_of_column_id == originals[name] for name, c in copies.items())
        assert (await ctx.db.get(Join, join_id)).right_column_id == date_key
        assert {level.id: level.key_attribute_id for level in (await ctx.db.scalars(
            select(HierarchyLevel).where(HierarchyLevel.id.in_(list(keys)))
        )).all()} == keys
        return {name: (c.id, originals[name]) for name, c in copies.items()}

    before = await linked_columns()
    assert {before[name][0] for name in ("fy_apr", "quarter_apr", "per_apr")} == period_level_keys
    with patch.object(table_attributes, "get_tenant_db", new=calendar_api.get_tenant_db):
        await table_attributes.sync_columns(
            ctx.project, ctx.model, table_id,
            [table_attributes.ColumnSyncItem(column_name="half_no", data_type="integer")], _USER,
        )
    await _bind(ctx, **mappings)
    after = await linked_columns()
    with patch.object(tables, "get_tenant_db", new=calendar_api.get_tenant_db):
        catalogue = await tables.list_tables_with_attributes(ctx.project, ctx.model, current_user=_USER)
        fields = next(row.attributes for row in catalogue if row.table.id == table_id)
        assert next(field.alias_of_column_id for field in fields if field.name == "half_no") == after["half_no"][1]
        with pytest.raises(HTTPException) as refused:
            await tables.delete_table(ctx.project, ctx.model, ctx.source, spine_id, current_user=_USER)
        assert refused.value.status_code == 409
        assert "calendar companion" in refused.value.detail
        await ctx.db.rollback()
    assert before.items() <= after.items()
    snapshot = await snapshot_model(ctx.model, ctx.db)
    copy_id, unused_id = after["half_no"]
    with patch.object(table_attributes, "get_tenant_db", new=calendar_api.get_tenant_db):
        with pytest.raises(HTTPException) as refused:
            await table_attributes.delete_table_attribute(
                ctx.project, ctx.model, spine_id, after["fy_apr"][1], "physical", _USER,
            )
        assert refused.value.status_code == 409
        assert "hierarchy levels" in refused.value.detail
        await ctx.db.rollback()
        await table_attributes.delete_table_attribute(
            ctx.project, ctx.model, spine_id, unused_id, "physical", _USER,
        )
    ctx.db.expunge_all()
    assert await ctx.db.get(ModelColumn, copy_id) is None
    assert await ctx.db.get(ModelColumn, unused_id) is None
    await acquire_model_definition_lock(ctx.db, ctx.model)
    await rehydrate_into_live(ctx.model, snapshot, ctx.db, mode=RehydrationMode.RESTORE)
    await ctx.db.commit()
    ctx.db.expunge_all()
    assert await linked_columns() == after


async def _check_generated_fiscal_hierarchy_refuses_gregorian_period_remap(run, entry):
    async with _lifecycle(run) as ctx:
        await _generate_with_date_hierarchy(ctx)
        cal = await _calendar(ctx)
        before = _snapshot_definition(await snapshot_model(ctx.model, ctx.db))
        assert cal.month_column != "month_no"
        with pytest.raises(HTTPException) as refused:
            if entry == "update":
                await calendar_api.update_calendar(
                    **_route(ctx), calendar_id=cal.id, current_user=_USER,
                    body=calendar_api.CalendarUpdateRequest(month_column="month_no"),
                )
            else:
                mappings = {slot: getattr(cal, slot) for slot in calendar_api._CALENDAR_COLUMN_FIELDS}
                await _bind(ctx, **{**mappings, "month_column": "month_no"}, year_caption_column="year_label")
        assert refused.value.status_code == 422
        assert "month_no" in refused.value.detail["message"]
        assert _snapshot_definition(await snapshot_model(ctx.model, ctx.db)) == before


async def _check_fiscal_hierarchy_checks_day_keys(run, entry, day_key):
    async with _lifecycle(run) as ctx:
        async with ctx.source_engine.begin() as source:
            await source.execute(text(
                f"ALTER TABLE {_q(ctx.calendar_name)} "
                "ADD COLUMN day_no integer GENERATED ALWAYS AS (EXTRACT(DAY FROM business_day)) STORED, "
                "ADD COLUMN day_date timestamp GENERATED ALWAYS AS (business_day + TIME '12:00') STORED, "
                "ADD COLUMN wrong_date date GENERATED ALWAYS AS ((business_day - INTERVAL '1 year')::date) STORED, "
                "ADD COLUMN month_no integer GENERATED ALWAYS AS (EXTRACT(MONTH FROM business_day)) STORED"
            ))
        mappings = dict(date_column="business_day", year_column="fy_apr", month_column="per_apr")
        bad_key = "month_no" if day_key == "day_no" else "wrong_date"
        other_valid_key = "day_date" if day_key == "day_no" else "day_no"
        initial_day = bad_key if entry == "batch" else other_valid_key
        registered = await _bind(ctx, **mappings, day_column=initial_day)
        spine = (await ctx.db.execute(select(ModelTable).where(ModelTable.table_type == "calendar"))).scalar_one()
        calendar_id = registered.id
        batch_route = dict(
            project_id=ctx.project, model_id=ctx.model, current_user=_USER,
            body=HierarchyBatchDateRequest(calendar_table_id=spine.id),
        )
        if entry != "batch":
            await hierarchies_api.batch_create_date_hierarchies(**batch_route)

        async def map_day(column):
            if entry == "update":
                await calendar_api.update_calendar(
                    **_route(ctx), calendar_id=calendar_id, current_user=_USER,
                    body=calendar_api.CalendarUpdateRequest(day_column=column),
                )
            else:
                await _bind(ctx, **mappings, day_column=column)

        before = _snapshot_definition(await snapshot_model(ctx.model, ctx.db))
        with pytest.raises(HTTPException) as refused:
            if entry == "batch":
                await hierarchies_api.batch_create_date_hierarchies(**batch_route)
            else:
                await map_day(bad_key)
        assert refused.value.status_code == 422
        assert "(day_column)" in refused.value.detail["message"]
        assert bad_key in refused.value.detail["message"]
        await ctx.db.rollback()
        assert _snapshot_definition(await snapshot_model(ctx.model, ctx.db)) == before

        await map_day(day_key)
        if entry == "batch":
            await hierarchies_api.batch_create_date_hierarchies(**batch_route)
        hierarchy = await _hierarchy(ctx)
        bound_name = hierarchy.name
        bound_anchor = await ctx.db.get(ModelColumn, uuid.UUID(hierarchy.date_config["source_attribute_id"]))
        assert bound_anchor.column_name == "business_day"
        fact_columns = {column.column_name: column for column in (await ctx.db.execute(
            select(ModelColumn).where(ModelColumn.model_table_id == ctx.fact_id)
        )).scalars()}
        fact_date = fact_columns["sale_date"]
        await hierarchies_api.generate_date_hierarchy(
            project_id=ctx.project, model_id=ctx.model, current_user=_USER,
            body=HierarchyGenerateDateRequest(
                name="Expression fiscal", source_attribute_id=fact_date.id,
                source_attribute_source="physical_column", template="y_m_d",
                calendar_type="fiscal", fiscal_year_start_month=4,
            ),
        )
        await acquire_model_definition_lock(ctx.db, ctx.model)
        ctx.db.add(Measure(
            model_id=ctx.model, name="sales", source_column_id=fact_columns["amount"].id,
            measure_type="standard", default_agg="sum",
        ))
        await ctx.db.commit()
        # The fixture has sales on the first day of each month. Add the last
        # day of the previous fiscal year to verify the boundary as well.
        async with ctx.source_engine.begin() as source:
            await source.execute(text(f'INSERT INTO "{ctx.src}".sales VALUES (DATE \'2025-03-31\', 500)'))

        slug = (await ctx.db.get(Model, ctx.model)).slug

        async def drill(hierarchy_name, year, period):
            day = quote_identifier("postgresql", f"{hierarchy_name}.Day")
            year_level, period_level = ("Fiscal Year", "Fiscal Period") if hierarchy_name == bound_name else ("Year", "Month")
            fiscal_year = quote_identifier("postgresql", f"{hierarchy_name}.{year_level}")
            fiscal_period = quote_identifier("postgresql", f"{hierarchy_name}.{period_level}")
            return await _deployed_model_rows(ctx, {
                "sql": f'SELECT {day}, SUM(sales) FROM "{slug}" '
                       f'WHERE {fiscal_year} = {year} AND {fiscal_period} = {period} GROUP BY {day}',
                "persona_id": None,
            })

        for year, period, expected in (
            (2024, 12, {1: 55, 31: 500}),
            (2025, 1, {1: 65}),
        ):
            assert await drill(bound_name, year, period) == await drill("Expression fiscal", year, period) == expected


async def _check_reconciled_fiscal_day_uses_the_joined_calendar_for_drilling(run, legacy, start):
    async with _lifecycle(run) as ctx:
        mappings = dict(
            date_column="business_day", year_column="fy_apr", month_column="per_apr",
            day_column="business_day", year_caption_column="fy_caption",
        )
        registered = await _bind(ctx, **mappings)
        fact_columns = {name: column_id for name, column_id in (await ctx.db.execute(
            select(ModelColumn.column_name, ModelColumn.id).where(ModelColumn.model_table_id == ctx.fact_id)
        )).all()}
        await acquire_model_definition_lock(ctx.db, ctx.model)
        hierarchy = await hierarchies_api._create_date_hierarchy_for_alias(
            ctx.db, model_id=ctx.model, table_id=ctx.fact_id, date_key_col_id=fact_columns["sale_date"],
            date_key_col_name="sale_date", grain=None, name="Legacy fiscal", calendar_type="fiscal",
            fiscal_year_start_month=4, calendar_table_id=registered.id,
        )
        hierarchy_id = hierarchy.id
        original_config = hierarchy.date_config
        generated_year_key = next(
            level.key_attribute_id for level in await hierarchies_api._levels_for_hierarchy(ctx.db, hierarchy_id)
            if level.time_unit == "year"
        )
        # A modeller's own time dimension on the generated year calculation.
        authored_dimension = Dimension(
            model_id=ctx.model, name="Authored fiscal year", user_defined_attribute_id=generated_year_key,
            is_time_dim=True, time_grain="year",
        )
        ctx.db.add(authored_dimension)
        ctx.db.add(Measure(
            model_id=ctx.model, name="sales", source_column_id=fact_columns["amount"],
            measure_type="standard", default_agg="sum",
        ))
        await ctx.db.commit()
        authored_dimension_id = authored_dimension.id
        async with ctx.source_engine.begin() as source:
            await source.execute(text(
                f'INSERT INTO "{ctx.src}".sales VALUES (DATE \'2025-03-31\', 500), (DATE \'2026-01-09\', 900)'
            ))
            await source.execute(text(
                f"ALTER TABLE {_q(ctx.calendar_name)} ADD COLUMN day_at_noon timestamp "
                "GENERATED ALWAYS AS (business_day + TIME '12:00') STORED, "
                "ADD COLUMN half_apr integer GENERATED ALWAYS AS (((per_apr - 1) / 6) + 1) STORED, "
                "ADD COLUMN quarter_apr integer GENERATED ALWAYS AS (((per_apr - 1) / 3) + 1) STORED"
            ))

        async def hierarchy_state():
            ctx.db.expire_all()
            saved = await ctx.db.get(HierarchyDefinition, hierarchy_id)
            return saved.date_config, [
                (level.id, level.key_attribute_id, level.key_attribute_source)
                for level in await hierarchies_api._levels_for_hierarchy(ctx.db, hierarchy_id)
            ]

        async def calendar_state():
            ctx.db.expire_all()
            saved = await ctx.db.get(CalendarTable, registered.id)
            return {
                field: getattr(saved, field)
                for field in (*calendar_api._CALENDAR_COLUMN_FIELDS, "year_caption_column")
            }

        async def update_periods(columns):
            await calendar_api.update_calendar(
                **_route(ctx), calendar_id=registered.id, current_user=_USER,
                body=calendar_api.CalendarUpdateRequest(
                    half_column=columns.get("half_column"), quarter_column=columns.get("quarter_column"),
                ),
            )

        complete = {**mappings, "half_column": "half_apr", "quarter_column": "quarter_apr"}
        previously_moved = start in ("bind", "update", "authored")
        fact_side = set()
        if previously_moved:
            # An earlier reconciliation moved some levels to the calendar and
            # left others on the fact date.
            await _bind(ctx, **complete)
            ctx.db.expire_all()
            await acquire_model_definition_lock(ctx.db, ctx.model)
            original_keys = {key["id"]: key for key in original_config["generated_level_keys"]}
            partly_moved = await hierarchies_api._levels_for_hierarchy(ctx.db, hierarchy_id)
            if start == "authored":
                # The modeller keyed Day on a fact-table calculation in the
                # level editor; its recorded generated key is the calendar one.
                day = next(level for level in partly_moved if level.time_unit == "day")
                day_id, day_name = day.id, day.name
                calendar_day = (day.key_attribute_id, day.key_attribute_source)
                authored_day = UserDefinedAttribute(
                    model_id=ctx.model, table_id=ctx.fact_id, name="authored_day",
                    expression='EXTRACT(DAY FROM "sale_date")::integer', output_data_type="integer",
                    validated=True,
                )
                ctx.db.add(authored_day)
                await ctx.db.flush()
                ctx.db.add(UserDefinedAttributeColumnRef(
                    attribute_id=authored_day.id, column_id=fact_columns["sale_date"],
                ))
                day.key_attribute_id, day.key_attribute_source = authored_day.id, "user_defined_attribute"
                fact_side = {day_id}
            else:
                fact_side = {level.id for level in partly_moved if level.time_unit in {"half", "quarter"}}
                for level in partly_moved:
                    if level.id in fact_side:
                        level.key_attribute_id = uuid.UUID(original_keys[str(level.id)]["key_attribute_id"])
                        level.key_attribute_source = original_keys[str(level.id)]["key_attribute_source"]
                saved = await ctx.db.get(HierarchyDefinition, hierarchy_id)
                saved.date_config = {**saved.date_config, "generated_level_keys": [
                    hierarchies_api._calendar_level_key(level) for level in partly_moved
                ]}
                # That earlier move took only the Day companion along: the
                # Half, Quarter and Period companions still read their
                # original fact-side calculations, Period beneath a level
                # already on the calendar.
                for dimension in (await ctx.db.execute(select(Dimension).where(Dimension.id.in_(
                    [uuid.UUID(value) for value in original_config["generated_dimension_ids"]]
                )))).scalars():
                    if dimension.time_grain in {"half", "quarter", "month"}:
                        level = next(item for item in partly_moved if item.time_unit == dimension.time_grain)
                        original = original_keys[str(level.id)]
                        physical = original["key_attribute_source"] == "physical_column"
                        dimension.source_column_id = uuid.UUID(original["key_attribute_id"]) if physical else None
                        dimension.user_defined_attribute_id = (
                            None if physical else uuid.UUID(original["key_attribute_id"])
                        )
                        if dimension.time_grain == "month":
                            period_companion = dimension.id, dimension.name
                            period_level_id, period_key = level.id, level.key_attribute_id
                if start == "bind":
                    # Generate recorded the Period level's previous key when it
                    # moved it; that history proves the companion was left behind.
                    ctx.db.add(CalendarHistoryProvenance(
                        token=uuid.uuid4(), model_id=ctx.model, data_source_id=ctx.source,
                        calendar_id=registered.id, physical_table=ctx.calendar_name,
                        generated_metadata={"hierarchy_level_keys": [{
                            "id": str(period_level_id),
                            **{
                                field: original_keys[str(period_level_id)][field]
                                for field in ("key_attribute_id", "key_attribute_source")
                            },
                            "key_encoding": None,
                        }]},
                    ))
            await ctx.db.commit()
        if start == "unrecorded":
            # Generation recorded no companion of its own: every time dimension
            # on the hierarchy's keys is the modeller's.
            await acquire_model_definition_lock(ctx.db, ctx.model)
            saved = await ctx.db.get(HierarchyDefinition, hierarchy_id)
            saved.date_config = {**saved.date_config, "generated_dimension_ids": []}
            await ctx.db.commit()

        async def dimension_keys():
            ctx.db.expire_all()
            return {
                dimension.id: (dimension.source_column_id, dimension.user_defined_attribute_id)
                for dimension in (await ctx.db.execute(
                    select(Dimension).where(Dimension.model_id == ctx.model)
                )).scalars()
            }

        async def companions_follow_levels():
            levels = {
                level.time_unit: level
                for level in await hierarchies_api._levels_for_hierarchy(ctx.db, hierarchy_id)
            }
            companions = {dimension.time_grain: dimension for dimension in (await ctx.db.execute(
                select(Dimension).where(Dimension.id.in_(
                    [uuid.UUID(value) for value in original_config["generated_dimension_ids"]]
                ))
            )).scalars()}
            assert set(companions) == set(levels)
            for unit, level in levels.items():
                physical = level.key_attribute_source == "physical_column"
                assert (companions[unit].source_column_id, companions[unit].user_defined_attribute_id) == (
                    (level.key_attribute_id, None) if physical else (None, level.key_attribute_id)
                ), unit
            assert (await ctx.db.get(Dimension, authored_dimension_id)).user_defined_attribute_id == generated_year_key
            return companions

        async def map_periods(columns):
            if start in ("update", "expression-update", "unrecorded"):
                await update_periods(columns)
            else:
                await _bind(ctx, **columns)

        before = await hierarchy_state()
        calendar_before = await calendar_state()
        if start == "authored":
            # The authored Day is never rewritten, and never left beneath
            # calendar levels: Bind and a period edit are both refused.
            for attempt in (lambda: _bind(ctx, **complete), lambda: update_periods(complete)):
                with pytest.raises(HTTPException) as refused:
                    await attempt()
                assert refused.value.status_code == 409
                stranded = refused.value.detail.split("cannot be keyed on the calendar table: ")[1].split(". ")[0]
                assert stranded == f"'{day_name}'"
                await ctx.db.rollback()
                assert await hierarchy_state() == before
                assert await calendar_state() == calendar_before
            # Keying Day on the calendar again repairs the hierarchy.
            await acquire_model_definition_lock(ctx.db, ctx.model)
            day = await ctx.db.get(HierarchyLevel, day_id)
            day.key_attribute_id, day.key_attribute_source = calendar_day
            await ctx.db.commit()
        else:
            # The calendar maps no half-year or quarter column, so those levels
            # cannot leave the fact date: nothing moves.
            with pytest.raises(HTTPException) as refused:
                await map_periods(mappings)
            assert refused.value.status_code == 409
            stranded = refused.value.detail.split("cannot be keyed on the calendar table: ")[1].split(". ")[0]
            assert sorted(stranded.split(", ")) == ["'Fiscal Half'", "'Fiscal Quarter'"]
            await ctx.db.rollback()
            assert await hierarchy_state() == before
            assert await calendar_state() == calendar_before

        mappings = complete
        if start == "update":
            # No history proves the Period companion was left behind rather
            # than re-keyed by the modeller: it is named, never guessed.
            with pytest.raises(HTTPException) as refused:
                await map_periods(mappings)
            assert refused.value.status_code == 409
            assert refused.value.detail.split("read the calendar: ")[1].split(". ")[0] == (
                f"'{period_companion[1]}'"
            )
            await ctx.db.rollback()
            assert await hierarchy_state() == before
            assert await calendar_state() == calendar_before
            # Keying the companion on its level's calendar column repairs it.
            await acquire_model_definition_lock(ctx.db, ctx.model)
            dimension = await ctx.db.get(Dimension, period_companion[0])
            dimension.source_column_id = period_key
            dimension.user_defined_attribute_id = None
            await ctx.db.commit()
        dimensions_before = await dimension_keys()
        await map_periods(mappings)
        after = await hierarchy_state()
        if start == "unrecorded":
            # The hierarchy moves; no dimension is taken along with it.
            assert all(moved[1] != kept[1] for moved, kept in zip(after[1], before[1]))
            assert await dimension_keys() == dimensions_before
            return
        # The calendar edit itself moves every recorded companion with its
        # level, before any later Bind.
        await companions_follow_levels()
        if previously_moved:
            # Levels already on the calendar keep their keys, fiscal Day included.
            assert [key for key in after[1] if key[0] not in fact_side] == [
                key for key in before[1] if key[0] not in fact_side
            ]
        await _bind(ctx, **mappings)
        assert await hierarchy_state() == after
        hierarchy = await ctx.db.get(HierarchyDefinition, hierarchy_id)
        levels = {level.time_unit: level for level in await hierarchies_api._levels_for_hierarchy(ctx.db, hierarchy.id)}
        day_key = await ctx.db.get(UserDefinedAttribute, levels["day"].key_attribute_id)
        year_key = await ctx.db.get(ModelColumn, levels["year"].key_attribute_id)
        day_ref = (await ctx.db.execute(select(UserDefinedAttributeColumnRef).where(
            UserDefinedAttributeColumnRef.attribute_id == day_key.id,
        ))).scalar_one()
        day_column = await ctx.db.get(ModelColumn, day_ref.column_id)
        assert day_key.output_data_type == "integer"
        assert day_key.table_id == day_column.model_table_id == year_key.model_table_id
        assert day_column.column_name == "business_day"
        assert {
            (await ctx.db.get(ModelColumn, levels[unit].key_attribute_id)).model_table_id
            for unit in ("half", "quarter", "month")
        } == {year_key.model_table_id}
        # Every generated companion dimension reads its level's key; the
        # modeller's own dimension keeps the calculation it was built on.
        companions = await companions_follow_levels()
        companion = companions["day"]
        # The moved Year level shows the caption the calendar declares.
        assert (await ctx.db.execute(
            select(ModelColumn.column_name)
            .join(HierarchyLevelAttribute, HierarchyLevelAttribute.attribute_id == ModelColumn.id)
            .where(HierarchyLevelAttribute.level_id == levels["year"].id, HierarchyLevelAttribute.role == "display")
        )).scalars().all() == ["fy_caption"]
        assert hierarchy.date_config["generated_level_keys"] == [
            hierarchies_api._calendar_level_key(level) for level in levels.values()
        ]

        slug = (await ctx.db.get(Model, ctx.model)).slug
        year, quarter, period, day = (quote_identifier("postgresql", f"{hierarchy.name}.{levels[unit].name}")
                                      for unit in ("year", "quarter", "month", "day"))
        flat_year, flat_quarter, flat_period, flat_day = (
            quote_identifier("postgresql", companions[unit].name) for unit in ("year", "quarter", "month", "day")
        )
        # The hierarchy levels and their flat companion dimensions group the
        # fact outside the calendar the same way.
        for fields in ((year, quarter, period, day), (flat_year, flat_quarter, flat_period, flat_day)):
            by_year, by_quarter, by_period, by_day = fields
            for predicate, expected in (
                (f"{by_year} = 2024 AND {by_period} = 12", {1: 55, 31: 500}),
                (f"{by_year} IS NULL AND {by_quarter} IS NULL AND {by_period} IS NULL", {None: 900}),
            ):
                assert await _deployed_model_rows(ctx, {
                    "sql": f'SELECT {by_day}, SUM(sales) FROM "{slug}" WHERE {predicate} GROUP BY {by_day}',
                    "persona_id": None,
                }) == expected

        if legacy:
            await acquire_model_definition_lock(ctx.db, ctx.model)
            day_key.expression = 'EXTRACT(DAY FROM ("business_day"))'
            await ctx.db.commit()
        await calendar_api.update_calendar(
            **_route(ctx), calendar_id=registered.id, current_user=_USER,
            body=calendar_api.CalendarUpdateRequest(day_column="day_at_noon"),
        )
        remapped_column = await ctx.db.get(ModelColumn, day_ref.column_id)
        assert remapped_column.column_name == "day_at_noon"
        assert remapped_column.model_table_id == year_key.model_table_id
        assert companion.user_defined_attribute_id == levels["day"].key_attribute_id == day_key.id
        assert await _deployed_model_rows(ctx, {
            "sql": f'SELECT {day}, SUM(sales) FROM "{slug}" WHERE {year} = 2024 AND {period} = 12 GROUP BY {day}',
            "persona_id": None,
        }) == {1: 55, 31: 500}


async def _check_batch_fiscal_hierarchy_reports_invalid_snowflake_mapping(run):
    async with _lifecycle(run) as ctx:
        async with ctx.source_engine.begin() as source:
            await source.execute(text(
                f"ALTER TABLE {_q(ctx.calendar_name)} "
                "ADD COLUMN day_no integer GENERATED ALWAYS AS (EXTRACT(DAY FROM business_day)) STORED"
            ))
        await _bind(ctx, date_column="business_day", year_column="fy_jul", month_column="per_apr", day_column="day_no")
        spine = (await ctx.db.execute(select(ModelTable).where(ModelTable.table_type == "calendar"))).scalar_one()
        day = (await ctx.db.execute(select(ModelColumn).where(
            ModelColumn.model_table_id == spine.id, ModelColumn.column_name == "day_no",
        ))).scalar_one()
        await acquire_model_definition_lock(ctx.db, ctx.model)
        day.data_type = "NUMBER(38,0)"
        await ctx.db.commit()
        ctx.connection.connection_type = "snowflake"
        # The connector folds the probe's unquoted result name to uppercase.
        result = {"fiscal_keys": ([{"MISMATCH": "year_column"}], ["MISMATCH"], None)}
        with patch.object(hierarchies_api, "_introspect_batch_via_router", return_value=result):
            with pytest.raises(HTTPException) as refused:
                await hierarchies_api.batch_create_date_hierarchies(
                    project_id=ctx.project, model_id=ctx.model, current_user=_USER,
                    body=HierarchyBatchDateRequest(calendar_table_id=spine.id),
                )
        assert refused.value.status_code == 422
        assert "fy_jul" in refused.value.detail["message"]
        assert refused.value.detail["field"] == "calendar_table_id"
        await ctx.db.rollback()


async def _check_batch_hierarchy_respects_omitted_mappings_after_rebinding_generated_calendar(run):
    async with _lifecycle(run) as ctx:
        generated = await _generate(ctx, 4)
        spine_id = (await ctx.db.execute(select(ModelTable.id).where(
            ModelTable.calendar_table_id == generated.id,
        ))).scalar_one()
        route = dict(
            project_id=ctx.project, model_id=ctx.model, current_user=_USER,
            body=HierarchyBatchDateRequest(calendar_table_id=spine_id),
        )
        await _bind(ctx, date_column="date_key", year_column="year_no")
        assert (await _calendar(ctx)).autocreated
        with pytest.raises(HTTPException) as refused:
            await hierarchies_api.batch_create_date_hierarchies(**route)
        assert refused.value.detail["code"] == "H2"
        await ctx.db.rollback()
        assert (await ctx.db.execute(select(HierarchyDefinition.id))).scalars().all() == []
        assert (await ctx.db.execute(select(ModelTable.id).where(
            ModelTable.calendar_table_id == generated.id,
        ))).scalars().all() == [spine_id]

        await _bind(ctx, date_column="date_key", year_column="year_no", month_column=generated.month_column)
        await hierarchies_api.batch_create_date_hierarchies(**route)
        hierarchy = await _hierarchy(ctx)
        levels = await hierarchies_api._levels_for_hierarchy(ctx.db, hierarchy.id)
        assert [level.time_unit for level in levels] == ["year", "month"]


async def _existing_variant_totals(ctx, *, level_name="Fiscal Year", year=None, keep_deployed=False):
    return await _deployed_model_rows(ctx, {"level": level_name, "year": year}, keep_deployed=keep_deployed)


async def _deployed_model_rows(ctx, request, *, keep_deployed=False):
    """Compile the persisted model in the router's own process, then execute on PG."""
    model = await ctx.db.get(Model, ctx.model)
    if not (keep_deployed and model.deployed_version_id is not None):
        versions = (await ctx.db.execute(select(ModelVersion.id))).scalars().all()
        version = ModelVersion(
            model_id=ctx.model, version_number=len(versions) + 1,
            snapshot_json=await snapshot_model(ctx.model, ctx.db), created_by="test",
        )
        ctx.db.add(version)
        await ctx.db.flush()
        model = await ctx.db.get(Model, ctx.model)
        model.deployed_version_id = version.id
        await ctx.db.commit()
    if ctx.compiler is None:
        schema = (await ctx.db.execute(text("SELECT current_schema()"))).scalar_one()
        router = Path(__file__).resolve().parents[3] / "query-router"
        # Keep service namespaces separate while importing the compiler once.
        script = '''
import asyncio, json, os, sys, traceback, uuid
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from shared.db.models import Model, HierarchyDefinition
from src.api.governed_query import _prepare_governed_stages
from src.parsing.sql_parser import parse_sql_to_ir
from src.security.persona_gate import bind_query_with_persona_surface
from src.rewrite.source_sql import _build_source_sql, rewrite_for_source
from src.semantic.snapshot_resolver import invalidate, reset_request_pins
async def main():
    engine = create_async_engine(os.environ["TESSALLITE_VERSIONING_DB_URL"],
        connect_args={"server_settings": {"search_path": sys.argv[1]}})
    try:
        while line := await asyncio.to_thread(sys.stdin.readline):
            body = json.loads(line)
            try:
                invalidate(body["model_id"])
                reset_request_pins()
                async with async_sessionmaker(engine)() as db:
                    model = await db.get(Model, uuid.UUID(body["model_id"]))
                    if "sql" in body:
                        query = parse_sql_to_ir(body["sql"], str(model.id), protocol="jdbc")
                        prepared = await _prepare_governed_stages(
                            query, db, model_id=model.id, principal=None, persona=None, persona_id=body["persona_id"],
                        )
                        packet = {"sql": await rewrite_for_source(prepared.bound, db, target_dialect="postgres")}
                    else:
                        hierarchy = (await db.execute(select(HierarchyDefinition).where(
                            HierarchyDefinition.model_id == model.id))).scalar_one()
                        field = hierarchy.name + "." + body["level"]
                        where = f'WHERE "{hierarchy.name}.Year" = {int(body["year"])}' if body["year"] is not None else ""
                        query = parse_sql_to_ir(f'SELECT "{field}", SUM(sales_prior) '
                            f'FROM "{model.slug}" {where} GROUP BY "{field}"', str(model.id), protocol="jdbc")
                        bound = await bind_query_with_persona_surface(query, db)
                        packet = {"sql": await _build_source_sql(bound, db, target_dialect="postgres")}
            except Exception:
                packet = {"error": traceback.format_exc()}
            print(json.dumps(packet), flush=True)
    finally:
        await engine.dispose()
asyncio.run(main())
'''
        ctx.compiler_errors = tempfile.TemporaryFile()
        ctx.compiler = await asyncio.create_subprocess_exec(
            sys.executable, "-c", script, schema, cwd=router,
            env={**os.environ, "PYTHONPATH": os.pathsep.join((str(router), str(router.parents[1])))},
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=ctx.compiler_errors,
        )
    child = ctx.compiler
    child.stdin.write((json.dumps({"model_id": str(ctx.model), **request}) + "\n").encode())
    await child.stdin.drain()
    reply = await asyncio.wait_for(child.stdout.readline(), 45)
    if not reply:
        ctx.compiler_errors.seek(0)
        raise AssertionError(ctx.compiler_errors.read().decode())
    result = json.loads(reply)
    assert "error" not in result, result.get("error")
    rows = await _source_rows(ctx, result["sql"])
    if not keep_deployed:
        (await ctx.db.get(Model, ctx.model)).deployed_version_id = None
        await ctx.db.commit()
    return rows


async def _check_calendar_month_remap_withdraws_encoding_and_history_restores_the_pair(run, entry):
    """Bug-12083: monthly prior-year values follow the current declared key."""
    async with _lifecycle(run) as ctx:
        registered = await _generate(ctx, 1, "standard")
        spine = (await ctx.db.execute(select(ModelTable).where(
            ModelTable.calendar_table_id == registered.id,
        ))).scalar_one()
        columns = {col.column_name: col for col in (await ctx.db.execute(
            select(ModelColumn).where(ModelColumn.model_table_id == spine.id)
        )).scalars().all()}
        fact_date_id = (await ctx.db.execute(select(ModelColumn.id).where(
            ModelColumn.model_table_id == ctx.fact_id, ModelColumn.column_name == "sale_date",
        ))).scalar_one()
        # A persisted table-bound standard hierarchy is supported independently
        # of the current batch UI's preference for date-expression hierarchies.
        hierarchy = await hierarchies_api._create_date_hierarchy_for_alias(
            ctx.db, model_id=ctx.model, table_id=spine.id,
            date_key_col_id=columns["date_key"].id, date_key_col_name="date_key",
            grain=None, name="Calendar", calendar_type="standard",
            calendar_table_id=registered.id,
            column_id_map={unit: columns[name].id for unit, name in [
                ("year", "year_no"), ("month", "month_no"), ("day", "day_no"),
            ]},
        )
        ctx.db.add(Join(model_id=ctx.model, left_table_id=ctx.fact_id, right_table_id=spine.id,
                        left_column_id=fact_date_id, right_column_id=columns["date_key"].id,
                        join_type="left", cardinality="many_to_one"))
        await ctx.db.commit()
        # A supported bound key uses a combined year/month encoding in a
        # retained physical column; Generate keeps the same output schema.
        async with ctx.source_engine.begin() as connection:
            await connection.execute(text(
                f'UPDATE {_q(ctx.calendar_name)} SET week_no = '
                'EXTRACT(YEAR FROM date_key)::int * 100 + EXTRACT(MONTH FROM date_key)::int'
            ))
        cal = await _calendar(ctx)
        await calendar_api.update_calendar(
            **_route(ctx), calendar_id=cal.id,
            body=calendar_api.CalendarUpdateRequest(month_column="week_no"), current_user=_USER,
        )
        month = (await ctx.db.execute(select(HierarchyLevel).where(
            HierarchyLevel.hierarchy_id == hierarchy.id, HierarchyLevel.time_unit == "month",
        ))).scalar_one()
        assert month.key_attribute_source == "physical_column"
        assert (await ctx.db.get(ModelColumn, month.key_attribute_id)).column_name == "week_no"
        await hierarchies_api.update_hierarchy_level(
            project_id=ctx.project, model_id=ctx.model, hierarchy_id=hierarchy.id,
            level_id=month.id, body=HierarchyLevelUpdate(key_encoding="year_month_integer"),
            current_user=_USER,
        )
        fact_columns = {col.column_name: col for col in (await ctx.db.execute(
            select(ModelColumn).where(ModelColumn.model_table_id == ctx.fact_id)
        )).scalars().all()}
        date_fields = {"date_dimension_column_id": fact_columns["sale_date"].id}
        ctx.db.add(Dimension(model_id=ctx.model, name="Sale date",
                             source_column_id=date_fields["date_dimension_column_id"],
                             is_time_dim=True, time_grain="day"))
        base = Measure(model_id=ctx.model, name="sales", source_column_id=fact_columns["amount"].id,
                       default_agg="sum", **date_fields)
        ctx.db.add(base)
        await ctx.db.flush()
        ctx.db.add(Measure(model_id=ctx.model, name="sales_prior", source_column_id=base.source_column_id,
                           default_agg="sum", variant_kind="prior_year", variant_of_measure_id=base.id,
                           **date_fields))
        await ctx.db.commit()
        before_key, level_id = month.key_attribute_id, month.id
        expected = {m: Decimal(m * 10 + 24) for m in range(1, 13)}
        assert await _existing_variant_totals(ctx, level_name="Month", year=2025) == {
            202500 + m: value for m, value in expected.items()
        }

        if entry == "update":
            generated = await calendar_api.update_calendar(
                **_route(ctx), calendar_id=cal.id,
                body=calendar_api.CalendarUpdateRequest(month_column="month_no"), current_user=_USER,
            )
        elif entry == "bind":
            generated = await _bind(ctx, calendar_type="standard", fiscal_year_start_month=1,
                                    date_column="date_key", year_column="year_no", month_column="month_no",
                                    day_column="day_no")
        else:
            generated = await _generate(ctx, 1, "standard")
        await ctx.db.refresh(month)
        assert month.key_attribute_id != before_key
        assert await _existing_variant_totals(ctx, level_name="Month", year=2025) == expected
        assert month.key_encoding is None
        if entry != "generate":
            return
        token = generated.history_provenance["token"]
        provenance = (await ctx.db.execute(select(CalendarHistoryProvenance).where(
            CalendarHistoryProvenance.token == uuid.UUID(token),
        ))).scalar_one()
        image, = [row for row in provenance.generated_metadata["hierarchy_level_keys"]
                  if row["id"] == str(level_id)]
        assert (image["key_attribute_id"], image["key_encoding"]) == (
            str(before_key), "year_month_integer",
        )
        for turn in range(2):
            await calendar_api.undo_auto_created_calendar(
                project_id=ctx.project, model_id=ctx.model, source_id=ctx.source,
                calendar_id=cal.id, body=calendar_api.CalendarUndoRequest(history_provenance=token),
                current_user=_USER,
            )
            await ctx.db.refresh(month)
            assert (month.key_attribute_id, month.key_encoding) == (before_key, "year_month_integer")
            # Undo restores metadata only. Redo rebinds the still-generated
            # physical table; it must clear and capture the declaration again.
            if turn == 0:
                await _bind(ctx, calendar_type="standard", fiscal_year_start_month=1,
                            **{field: getattr(generated, field) for field in calendar_api._CALENDAR_COLUMN_FIELDS},
                            history_provenance=token)
                await ctx.db.refresh(month)
                assert month.key_encoding is None
                assert await _existing_variant_totals(ctx, level_name="Month", year=2025) == expected


async def _check_date_mapping_remap_keeps_an_existing_time_variant_executable(run, period_date_source):
    """Bug-11896 / Bug-11901: either period-date endpoint keeps its generated join."""
    async with _lifecycle(run) as ctx:
        await _bind(ctx, date_column="business_day", year_column="fy_apr", month_column="per_apr")
        spine = (await ctx.db.execute(select(ModelTable).where(
            ModelTable.model_id == ctx.model, ModelTable.table_type == "calendar",
        ))).scalar_one()
        fact_columns = {col.column_name: col for col in (await ctx.db.execute(
            select(ModelColumn).where(ModelColumn.model_table_id == ctx.fact_id)
        )).scalars().all()}
        fact_date = fact_columns["sale_date"].id
        date_reference = ("column", fact_date)
        date_fields = {"date_dimension_column_id": fact_date}
        if period_date_source == "uda":
            date_uda = UserDefinedAttribute(
                model_id=ctx.model, table_id=ctx.fact_id, name="effective_date",
                expression='"sale_date"', output_data_type="date", validated=True,
            )
            ctx.db.add(date_uda)
            await ctx.db.flush()
            ctx.db.add(UserDefinedAttributeColumnRef(attribute_id=date_uda.id, column_id=fact_date))
            ctx.db.add(Dimension(model_id=ctx.model, name="Effective date",
                                 user_defined_attribute_id=date_uda.id, is_time_dim=True, time_grain="day"))
            date_reference = ("uda", date_uda.id)
            date_fields = {"date_dimension_uda_id": date_uda.id}
        ctx.db.add(Dimension(model_id=ctx.model, name="Sale date", source_column_id=fact_date,
                             is_time_dim=True, time_grain="day"))
        base = Measure(model_id=ctx.model, name="sales", source_column_id=fact_columns["amount"].id,
                       default_agg="sum", **date_fields)
        ctx.db.add(base)
        await ctx.db.flush()
        ctx.db.add(Measure(
            model_id=ctx.model, name="sales_prior", source_column_id=base.source_column_id,
            default_agg="sum", variant_kind="prior_year", variant_of_measure_id=base.id,
            **date_fields,
        ))
        await ctx.db.commit()
        await hierarchies_api.batch_create_date_hierarchies(
            project_id=ctx.project, model_id=ctx.model,
            body=HierarchyBatchDateRequest(calendar_table_id=spine.id, column_ids=[fact_date]),
            current_user=_USER,
        )
        if period_date_source != "calendar":
            hierarchy = await _hierarchy(ctx)
            update = HierarchyUpdate(date_config={
                **hierarchy.date_config, "source_attribute_id": str(date_reference[1]),
                "source_attribute_source": (
                    "user_defined_attribute" if period_date_source == "uda" else "physical_column"
                ),
            })
            hierarchy_id = hierarchy.id
            arguments = dict(
                project_id=ctx.project, model_id=ctx.model, hierarchy_id=hierarchy_id,
                body=update, current_user=_USER,
            )
            try:
                await hierarchies_api.update_hierarchy(**arguments)
            except HTTPException as warning:
                if not isinstance(warning.detail, dict) or warning.detail.get("code") != "IMPACT_ACKNOWLEDGEMENT_REQUIRED":
                    raise
                await ctx.db.rollback()
                await hierarchies_api.update_hierarchy(
                    **arguments, request=MagicMock(headers={"X-Impact-Acknowledged": warning.detail["analysis_id"]}),
                )
        before = await _existing_variant_totals(ctx)
        async with ctx.source_engine.begin() as conn:
            await conn.execute(text(
                f'ALTER TABLE {_q(ctx.calendar_name)} ADD COLUMN new_business_day date, '
                'ADD COLUMN shifted_year integer, ADD COLUMN shifted_period integer'
            ))
            await conn.execute(text(
                f'UPDATE {_q(ctx.calendar_name)} SET new_business_day = business_day + 1'
            ))
            await conn.execute(text(
                f'UPDATE {_q(ctx.calendar_name)} SET '
                'shifted_year = EXTRACT(YEAR FROM new_business_day) '
                '    - CASE WHEN EXTRACT(MONTH FROM new_business_day) < 4 THEN 1 ELSE 0 END, '
                'shifted_period = (EXTRACT(MONTH FROM new_business_day)::int + 8) % 12 + 1'
            ))
        await _bind(ctx, date_column="new_business_day", year_column="shifted_year", month_column="shifted_period")
        hierarchy = await _hierarchy(ctx)
        joins = (await ctx.db.execute(select(Join))).scalars().all()
        assert hierarchy_built_on(hierarchy, date_reference, joins)
        after = await _existing_variant_totals(ctx)
        expected = await _source_rows(ctx, f'''
            WITH totals AS (
                SELECT c.shifted_year AS year, SUM(s.amount) AS total
                FROM "{ctx.src}".sales s LEFT JOIN {_q(ctx.calendar_name)} c
                  ON s.sale_date = c.new_business_day GROUP BY c.shifted_year
            ), known AS (
                SELECT year, LAG(total) OVER (ORDER BY year) AS prior_total
                FROM totals WHERE year IS NOT NULL
            )
            SELECT year, prior_total FROM known
            UNION ALL SELECT year, NULL FROM totals WHERE year IS NULL
        ''')
        assert after == expected
        # A missing calendar date belongs to no year. Keep its row without
        # promoting its total to the first established year's prior value.
        assert after[None] is None
        assert after[min(year for year in after if year is not None)] is None
        assert after != before
        previous_config = dict((await _hierarchy(ctx)).date_config)
        previous_join = (await ctx.db.execute(select(Join))).scalar_one()
        previous_join_record = {
            "id": str(previous_join.id), "right_column_id": str(previous_join.right_column_id),
        }
        generated = await _generate(ctx, 4, confirm_rebuild=True)
        history = (await ctx.db.execute(select(CalendarHistoryProvenance).where(
            CalendarHistoryProvenance.token == uuid.UUID(generated.history_provenance["token"]),
        ))).scalar_one().generated_metadata
        assert history["hierarchy_date_configs"] == ([{
            "id": str(hierarchy.id), "date_config": previous_config,
        }])
        if period_date_source != "calendar":
            remapped = (await _hierarchy(ctx)).date_config
            # Calendar keys changed even with a fact/UDA period date. History
            # now restores their generated ownership alongside the date binding.
            assert remapped == {**previous_config, "generated_level_keys": remapped["generated_level_keys"]}
            levels = (await ctx.db.execute(select(HierarchyLevel).where(
                HierarchyLevel.hierarchy_id == hierarchy.id,
            ).order_by(HierarchyLevel.ordinal))).scalars().all()
            assert remapped["generated_level_keys"] == [
                {"id": str(level.id), "key_attribute_id": str(level.key_attribute_id),
                 "key_attribute_source": level.key_attribute_source, "time_unit": level.time_unit}
                for level in levels
            ]
        assert history["join_right_columns"] == [previous_join_record]
        hierarchy = await _hierarchy(ctx)
        joins = (await ctx.db.execute(select(Join))).scalars().all()
        assert hierarchy_built_on(hierarchy, date_reference, joins)


async def _check_repeated_generate_preserves_authored_levels_and_their_attributes(run, key_source):
    """Bug-12107: a generated hierarchy does not own levels added through the editor."""
    async with _lifecycle(run) as ctx:
        hierarchy = await _generate_with_date_hierarchy(ctx, "retail_445")
        hierarchy_id = hierarchy.id
        columns = (await ctx.db.execute(select(ModelColumn).where(
            ModelColumn.model_table_id == ctx.fact_id,
        ))).scalars().all()
        fact_columns = {column.column_name: column for column in columns}
        key = fact_columns["sale_date"]
        source = "physical_column"
        attribute_id = fact_columns["amount"].id
        if key_source == "uda":
            key = UserDefinedAttribute(
                model_id=ctx.model, table_id=ctx.fact_id, name="trading_date",
                expression='"sale_date"', output_data_type="date", validated=True,
            )
            ctx.db.add(key)
            await ctx.db.flush()
            ctx.db.add(UserDefinedAttributeColumnRef(
                attribute_id=key.id, column_id=fact_columns["sale_date"].id,
            ))
            source = "user_defined_attribute"
        elif key_source == "calendar":
            level_key = (await ctx.db.execute(select(HierarchyLevel.key_attribute_id).where(
                HierarchyLevel.hierarchy_id == hierarchy_id, HierarchyLevel.ordinal == 0,
            ))).scalar_one()
            calendar_table = (await ctx.db.get(ModelColumn, level_key)).model_table_id
            key = (await ctx.db.execute(select(ModelColumn).where(
                ModelColumn.model_table_id == calendar_table,
                ModelColumn.column_name == "date_key",
            ))).scalar_one()
            attribute_id = (await ctx.db.execute(select(ModelColumn.id).where(
                ModelColumn.model_table_id == key.model_table_id,
                ModelColumn.column_name == "year_label",
            ))).scalar_one()
        key_id = key.id
        await ctx.db.commit()
        level = await hierarchies_api.create_hierarchy_level(
            project_id=ctx.project, model_id=ctx.model, hierarchy_id=hierarchy_id,
            body=HierarchyLevelCreate(
                name="Trading day", ordinal=4, key_attribute_id=key_id,
                key_attribute_source=source, time_unit="day",
                attributes=[HierarchyLevelAttributeCreate(
                    attribute_id=attribute_id, attribute_source="physical_column", role="display",
                )],
            ), current_user=_USER,
        )
        level_id = level.id
        attribute = (await ctx.db.execute(select(HierarchyLevelAttribute).where(
            HierarchyLevelAttribute.level_id == level_id,
        ))).scalar_one()
        attribute_identity = (attribute.id, attribute.attribute_id, attribute.role)
        before = await snapshot_model(ctx.model, ctx.db)
        generated = await _generate(ctx, 4, "retail_445")
        ctx.db.expire_all()
        saved = await ctx.db.get(HierarchyLevel, level_id)
        assert saved is not None
        assert (saved.key_attribute_id, saved.key_attribute_source, saved.time_unit) == (key_id, source, "day")
        attribute = (await ctx.db.execute(select(HierarchyLevelAttribute).where(
            HierarchyLevelAttribute.level_id == level_id,
        ))).scalar_one()
        assert (attribute.id, attribute.attribute_id, attribute.role) == attribute_identity
        assert not any("Removed generated hierarchy levels" in warning for warning in generated.warnings)
        await calendar_api.undo_auto_created_calendar(
            project_id=ctx.project, model_id=ctx.model, source_id=ctx.source,
            calendar_id=generated.id,
            body=calendar_api.CalendarUndoRequest(history_provenance=generated.history_provenance["token"]),
            current_user=_USER,
        )
        after = await snapshot_model(ctx.model, ctx.db)
        before.pop("exported_at")
        after.pop("exported_at")
        assert after == before


async def _check_calendar_level_insertion_and_movement_preserve_unique_positions(run, ordinal):
    """Bug-12111: valid insertion and movement never collide with stored positions."""
    async with _lifecycle(run) as ctx:
        hierarchy = await _generate_with_date_hierarchy(ctx)
        hierarchy_id = hierarchy.id
        levels = (await ctx.db.execute(select(HierarchyLevel).where(
            HierarchyLevel.hierarchy_id == hierarchy_id,
        ).order_by(HierarchyLevel.ordinal))).scalars().all()
        expected_ids = [level.id for level in levels]
        fact_columns = {column.column_name: column.id for column in (await ctx.db.execute(
            select(ModelColumn).where(ModelColumn.model_table_id == ctx.fact_id)
        )).scalars().all()}
        created = await hierarchies_api.create_hierarchy_level(
            project_id=ctx.project, model_id=ctx.model, hierarchy_id=hierarchy_id,
            body=HierarchyLevelCreate(name="Trading date", ordinal=ordinal,
                key_attribute_id=fact_columns["sale_date"], key_attribute_source="physical_column",
                attributes=[HierarchyLevelAttributeCreate(
                    attribute_id=fact_columns["amount"], attribute_source="physical_column", role="display",
                )]), current_user=_USER,
        )
        expected_ids.insert(ordinal, created.id)
        attribute_id = (await ctx.db.execute(select(HierarchyLevelAttribute.id).where(
            HierarchyLevelAttribute.level_id == created.id,
        ))).scalar_one()

        async def check_order():
            rows = (await ctx.db.execute(select(HierarchyLevel).where(
                HierarchyLevel.hierarchy_id == hierarchy_id,
            ).order_by(HierarchyLevel.ordinal))).scalars().all()
            assert [level.id for level in rows] == expected_ids
            assert [level.ordinal for level in rows] == list(range(len(expected_ids)))
            assert (await ctx.db.get(HierarchyLevel, created.id)).key_attribute_id == fact_columns["sale_date"]
            assert (await ctx.db.get(HierarchyLevelAttribute, attribute_id)).level_id == created.id

        await check_order()
        for target in (5, 0, 3):
            expected_ids.remove(created.id)
            expected_ids.insert(target, created.id)
            await hierarchies_api.update_hierarchy_level(
                project_id=ctx.project, model_id=ctx.model, hierarchy_id=hierarchy_id,
                level_id=created.id, body=HierarchyLevelUpdate(ordinal=target), current_user=_USER,
            )
            await check_order()
        # Move the authored level while preserving the order of the declared time units.
        expected_ids.remove(created.id)
        expected_ids.insert(0, created.id)
        await hierarchies_api.reorder_hierarchy_levels(
            project_id=ctx.project, model_id=ctx.model, hierarchy_id=hierarchy_id,
            body=HierarchyReorderRequest(level_ids_in_order=expected_ids), current_user=_USER,
        )
        await check_order()


async def _check_generate_refuses_removed_keys_without_current_generated_ownership(run, ownership):
    """Bug-12107: neither a hierarchy marker nor an obsolete key proves ownership."""
    async with _lifecycle(run) as ctx:
        hierarchy = await _generate_with_date_hierarchy(ctx)
        hierarchy_id = hierarchy.id
        level = (await ctx.db.execute(select(HierarchyLevel).where(
            HierarchyLevel.hierarchy_id == hierarchy_id, HierarchyLevel.time_unit == "half",
        ))).scalar_one()
        level_id, key_id = level.id, level.key_attribute_id
        if ownership == "missing":
            hierarchy.date_config = {
                key: value for key, value in hierarchy.date_config.items()
                if key != "generated_level_keys"
            }
            await ctx.db.commit()
        elif ownership == "changed":
            await ctx.db.commit()
            await hierarchies_api.update_hierarchy_level(
                project_id=ctx.project, model_id=ctx.model, hierarchy_id=hierarchy_id,
                level_id=level_id, body=HierarchyLevelUpdate(time_unit="quarter"), current_user=_USER,
            )
        else:
            await ctx.db.commit()
            await hierarchies_api.delete_hierarchy_level(
                project_id=ctx.project, model_id=ctx.model, hierarchy_id=hierarchy_id,
                level_id=level_id, current_user=_USER,
            )
            created = await hierarchies_api.create_hierarchy_level(
                project_id=ctx.project, model_id=ctx.model, hierarchy_id=hierarchy_id,
                body=HierarchyLevelCreate(name="My half", ordinal=1,
                    key_attribute_id=key_id, key_attribute_source="physical_column", time_unit="half"),
                current_user=_USER,
            )
            level_id = created.id
        before = await snapshot_model(ctx.model, ctx.db)
        with pytest.raises(HTTPException) as refused:
            await _generate(ctx, 4, "retail_445")
        assert refused.value.status_code == 409
        expected_name = "My half" if ownership == "authored" else "Fiscal Half"
        assert expected_name in refused.value.detail
        await ctx.db.rollback()
        assert (await ctx.db.get(HierarchyLevel, level_id)).key_attribute_id == key_id
        after = await snapshot_model(ctx.model, ctx.db)
        before.pop("exported_at")
        after.pop("exported_at")
        assert after == before
        async with ctx.source_engine.connect() as source:
            assert (await source.execute(text(
                f'SELECT count(half_no) FROM {_q(ctx.calendar_name)}'
            ))).scalar_one() == 1096


async def _check_type_change_removes_unavailable_generated_levels_and_names_them(run, calendar_type, removed, entry):
    """Published storage refuses; draft pruning removes only proven generated levels."""
    async with _lifecycle(run) as ctx:
        hierarchy = await _generate_with_date_hierarchy(ctx)
        hierarchy_id, hierarchy_name = hierarchy.id, hierarchy.name
        original = await _calendar(ctx)
        calendar_id = original.id
        version = ModelVersion(
            model_id=ctx.model, version_number=1,
            snapshot_json=await snapshot_model(ctx.model, ctx.db), created_by="test",
        )
        ctx.db.add(version)
        await ctx.db.flush()
        model = await ctx.db.get(Model, ctx.model)
        model.deployed_version_id = version.id
        await ctx.db.commit()
        deployed_version_id, deployed_snapshot = version.id, version.snapshot_json
        with pytest.raises(HTTPException) as protected:
            await _generate(ctx, 4)
        assert protected.value.detail["code"] == "CALENDAR_PUBLISHED_STORAGE_IN_USE"
        await ctx.db.rollback()
        (await ctx.db.get(Model, ctx.model)).deployed_version_id = None
        await ctx.db.commit()
        assert (await _generate(ctx, 4)).warnings == []
        before = (await ctx.db.execute(select(HierarchyLevel).where(
            HierarchyLevel.hierarchy_id == hierarchy_id,
        ))).scalars().all()
        before_names = {level.name for level in before}
        removed_keys = {level.key_attribute_id for level in before if level.name in removed}
        if entry == "generate":
            response = await _generate(ctx, 4, calendar_type)
        else:
            cal = await _calendar(ctx)
            response = await calendar_api.update_calendar(
                **_route(ctx), calendar_id=cal.id,
                body=calendar_api.CalendarUpdateRequest(calendar_type=calendar_type),
                current_user=_USER,
            )
        warning = " ".join(response.warnings)
        assert warning.count("live reports on the deployed model") == 1
        assert "straight away" in warning
        assert "modeller's and operations' responsibility" in warning
        assert "Removed" in warning
        assert hierarchy_name in warning
        assert all(name in warning for name in removed)
        assert "could not rebuild" not in warning
        assert response.id == calendar_id
        assert response.table_name == ctx.calendar_name
        ctx.db.expire_all()
        assert (await ctx.db.get(Model, ctx.model)).deployed_version_id is None
        assert (await ctx.db.get(ModelVersion, deployed_version_id)).snapshot_json == deployed_snapshot
        levels = (await ctx.db.execute(select(HierarchyLevel).where(
            HierarchyLevel.hierarchy_id == hierarchy_id,
        ).order_by(HierarchyLevel.ordinal))).scalars().all()
        assert {level.name for level in levels} == before_names - removed
        assert [level.ordinal for level in levels] == list(range(len(levels)))
        assert not (await ctx.db.execute(select(Dimension.id).where(
            Dimension.source_column_id.in_(removed_keys),
        ))).scalars().all()
        # Every surviving physical level can still read its source column.
        for level in levels:
            column = await ctx.db.get(ModelColumn, level.key_attribute_id)
            async with ctx.source_engine.connect() as conn:
                await conn.execute(text(f'SELECT "{column.column_name}" FROM {_q(ctx.calendar_name)} LIMIT 1'))

        # Reads and repeating the same type/month change never replay the
        # change warning, even while old-type hierarchies still exist.
        listed = await calendar_api.list_calendars(
            project_id=ctx.project, model_id=ctx.model, source_id=ctx.source,
            current_user=_USER,
        )
        assert len(listed) == 1 and listed[0].warnings == []
        unchanged = await calendar_api.update_calendar(
            **_route(ctx), calendar_id=calendar_id,
            body=calendar_api.CalendarUpdateRequest(calendar_type=calendar_type),
            current_user=_USER,
        )
        assert unchanged.warnings == []
        assert (await _generate(ctx, 4, calendar_type)).warnings == []


async def _check_pruning_keeps_authored_time_dimensions_on_a_removed_key(run, provenance):
    """Bug-11804: a shared key and time flag never authorize deleting authored work."""
    async with _lifecycle(run) as ctx:
        hierarchy = await _generate_with_date_hierarchy(ctx)
        hierarchy_id = hierarchy.id
        half_key = (await ctx.db.execute(select(HierarchyLevel.key_attribute_id).where(
            HierarchyLevel.hierarchy_id == hierarchy_id, HierarchyLevel.time_unit == "half",
        ))).scalar_one()
        generated_ids = [str(value) for value in (await ctx.db.execute(
            select(Dimension.id).where(Dimension.model_id == ctx.model)
        )).scalars().all()]
        assert generated_ids
        if provenance != "hierarchy":
            hierarchy.date_config = {
                key: value for key, value in hierarchy.date_config.items()
                if key != "generated_dimension_ids"
            }
            await ctx.db.flush()
        if provenance == "history":
            cal = await _calendar(ctx)
            ctx.db.add(CalendarHistoryProvenance(
                token=uuid.uuid4(), model_id=ctx.model, data_source_id=ctx.source,
                calendar_id=cal.id, physical_table=ctx.calendar_name,
                generated_metadata={"generated_dimension_ids": generated_ids},
            ))
        authored = Dimension(
            model_id=ctx.model, name="My half year", source_column_id=half_key,
            is_time_dim=True, time_grain="half",
        )
        ctx.db.add(authored)
        await ctx.db.commit()
        authored_id = authored.id
        with pytest.raises(HTTPException) as refused:
            await _generate(ctx, 4, "retail_445")
        assert refused.value.status_code == 409
        assert "My half year" in refused.value.detail
        await ctx.db.rollback()
        ctx.db.expire_all()
        assert (await ctx.db.get(Dimension, authored_id)).source_column_id == half_key
        assert (await ctx.db.get(HierarchyDefinition, hierarchy_id)).calendar_type == "fiscal"
        async with ctx.source_engine.connect() as conn:
            assert (await conn.execute(text(
                f'SELECT COUNT(half_no) FROM {_q(ctx.calendar_name)}'
            ))).scalar() > 0
        await ctx.db.delete(await ctx.db.get(Dimension, authored_id))
        await ctx.db.commit()
        if provenance == "unknown":
            # No names or time flags can substitute for missing provenance.
            with pytest.raises(HTTPException) as still_refused:
                await _generate(ctx, 4, "retail_445")
            assert still_refused.value.status_code == 409
            await ctx.db.rollback()
        else:
            response = await _generate(ctx, 4, "retail_445")
            assert any("Removed generated hierarchy levels" in warning for warning in response.warnings)
            assert not (await ctx.db.execute(select(Dimension.id).where(
                Dimension.source_column_id == half_key,
            ))).scalars().all()


async def _check_generate_refuses_references_to_a_caption_the_new_type_does_not_emit(run, calendar_type, reference):
    """Bug-11805: only actual generated output can satisfy a retained reference."""
    async with _lifecycle(run) as ctx:
        await _generate_with_date_hierarchy(ctx)
        year = await _year_level(ctx)
        key = await ctx.db.get(ModelColumn, year.key_attribute_id)
        caption = (await ctx.db.execute(select(ModelColumn).where(
            ModelColumn.model_table_id == key.model_table_id,
            ModelColumn.column_name == "year_label",
        ))).scalar_one()
        if reference == "dimension":
            ctx.db.add(Dimension(
                model_id=ctx.model, name="My year caption", source_column_id=caption.id,
            ))
        else:
            date_key = (await ctx.db.execute(select(ModelColumn.id).where(
                ModelColumn.model_table_id == key.model_table_id,
                ModelColumn.column_name == "date_key",
            ))).scalar_one()
            authored = HierarchyDefinition(model_id=ctx.model, name="My year caption", type="explicit")
            ctx.db.add(authored)
            await ctx.db.flush()
            level = HierarchyLevel(
                hierarchy_id=authored.id, name="Date", ordinal=0,
                key_attribute_id=date_key, key_attribute_source="physical_column",
            )
            ctx.db.add(level)
            await ctx.db.flush()
            ctx.db.add(HierarchyLevelAttribute(
                level_id=level.id, attribute_id=caption.id,
                attribute_source="physical_column", role="display",
            ))
        await ctx.db.commit()
        with pytest.raises(HTTPException) as refused:
            await _generate(ctx, 4, calendar_type)
        assert refused.value.status_code == 409
        assert "My year caption" in refused.value.detail
        await ctx.db.rollback()
        assert (await _calendar(ctx)).calendar_type == "fiscal"
        async with ctx.source_engine.connect() as conn:
            assert (await conn.execute(text(
                f'SELECT COUNT(year_label) FROM {_q(ctx.calendar_name)}'
            ))).scalar() > 0


async def _check_generate_does_not_retarget_an_authored_time_dimension(run):
    """Bug-11820: a modeller's own fiscal year must not silently become an ISO year."""
    async with _lifecycle(run) as ctx:
        await _generate_with_date_hierarchy(ctx)
        year = await _year_level(ctx)
        old_key = year.key_attribute_id
        authored = Dimension(
            model_id=ctx.model, name="My fiscal year", source_column_id=old_key,
            is_time_dim=True, time_grain="year",
        )
        ctx.db.add(authored)
        await ctx.db.commit()
        authored_id = authored.id
        with pytest.raises(HTTPException) as refused:
            await _generate(ctx, 4, "iso_week")
        assert refused.value.status_code == 409
        assert "My fiscal year" in refused.value.detail
        await ctx.db.rollback()
        assert (await ctx.db.get(Dimension, authored_id)).source_column_id == old_key
        async with ctx.source_engine.connect() as conn:
            assert (await conn.execute(text(
                f'SELECT COUNT(year_no) FROM {_q(ctx.calendar_name)}'
            ))).scalar() > 0


async def _check_history_undo_refuses_incompatible_source_period_state(run, new_type):
    """PER17-001: source DDL is not reversed when fiscal metadata is undone."""
    async with _lifecycle(run) as ctx:
        await _generate_with_date_hierarchy(ctx)
        second_date = ModelColumn(model_table_id=ctx.fact_id, column_name="settled_date", data_type="date")
        ctx.db.add(second_date)
        await ctx.db.flush()
        async with ctx.source_engine.begin() as conn:
            await conn.execute(text(f'ALTER TABLE "{ctx.src}".sales ADD COLUMN settled_date date'))
            await conn.execute(text(f'UPDATE "{ctx.src}".sales SET settled_date = sale_date'))
        await ctx.db.commit()
        spine_id = (await ctx.db.execute(select(ModelTable.id).where(
            ModelTable.model_id == ctx.model, ModelTable.table_type == "calendar",
        ))).scalar_one()
        await hierarchies_api.batch_create_date_hierarchies(
            project_id=ctx.project, model_id=ctx.model,
            body=HierarchyBatchDateRequest(
                calendar_table_id=spine_id, column_ids=[second_date.id],
            ), current_user=_USER,
        )
        month = 7 if new_type == "fiscal" else 1
        generated = await _generate(ctx, month, new_type)
        cal = await _calendar(ctx)
        starts = (await ctx.db.execute(select(HierarchyDefinition.fiscal_year_start_month))).scalars().all()
        assert starts == [month, month]
        if new_type == "fiscal":
            token = uuid.UUID(generated.history_provenance["token"])
            provenance = (await ctx.db.execute(select(CalendarHistoryProvenance).where(
                CalendarHistoryProvenance.token == token,
            ))).scalar_one()
            provenance.generated_metadata = {
                key: value for key, value in provenance.generated_metadata.items()
                if key not in {"hierarchy_level_attributes", "year_caption_column"}
            }
            await ctx.db.commit()
        async with ctx.source_engine.connect() as conn:
            physical_before = (await conn.execute(text(
                f'SELECT to_jsonb(c) FROM {_q(ctx.calendar_name)} c ORDER BY date_key'
            ))).scalars().all()
        model_before = await snapshot_model(ctx.model, ctx.db)
        model_before.pop("exported_at")
        with pytest.raises(HTTPException) as refused:
            await calendar_api.undo_auto_created_calendar(
                project_id=ctx.project, model_id=ctx.model, source_id=ctx.source,
                calendar_id=cal.id,
                body=calendar_api.CalendarUndoRequest(
                    history_provenance=generated.history_provenance["token"],
                ), current_user=_USER,
            )
        assert refused.value.status_code == 409
        await ctx.db.rollback()
        model_after = await snapshot_model(ctx.model, ctx.db)
        model_after.pop("exported_at")
        assert model_after == model_before
        async with ctx.source_engine.connect() as conn:
            physical_after = (await conn.execute(text(
                f'SELECT to_jsonb(c) FROM {_q(ctx.calendar_name)} c ORDER BY date_key'
            ))).scalars().all()
        assert physical_after == physical_before


async def _check_caption_history_undo_refuses_an_incomplete_inverse_atomically(run, reason):
    """A failed caption inverse leaves the calendar and every other row unchanged."""
    async with _lifecycle(run) as ctx:
        await _generate_with_date_hierarchy(ctx)
        cal = await _calendar(ctx)
        async with ctx.source_engine.begin() as source:
            await source.execute(text(
                f'UPDATE {_q(ctx.calendar_name)} SET month_no = {_q(cal.month_column)}'
            ))
        await _use_legacy_fiscal_month_storage(ctx)
        original_attribute = (await ctx.db.execute(select(HierarchyLevelAttribute))).scalar_one()
        level_id, column_id = original_attribute.level_id, original_attribute.attribute_id
        generated = await _generate(ctx, 1, "standard")
        calendar_id = (await _calendar(ctx)).id
        token = uuid.UUID(generated.history_provenance["token"])
        provenance = (await ctx.db.execute(select(CalendarHistoryProvenance).where(
            CalendarHistoryProvenance.token == token,
        ))).scalar_one()
        if reason == "older_history":
            provenance.generated_metadata = {
                key: value for key, value in provenance.generated_metadata.items()
                if key != "hierarchy_level_attributes"
            }
        else:
            ctx.db.add(HierarchyLevelAttribute(
                level_id=level_id, attribute_id=column_id,
                attribute_source="physical_column", role="display",
            ))
            source_period = provenance.generated_metadata["source_period_provenance"]
            provenance.generated_metadata = {
                **provenance.generated_metadata,
                "source_period_provenance": {
                    **source_period,
                    "previous_period": {
                        "after_definition": source_period["after_definition"],
                        "requested_start_date": source_period["requested_start_date"],
                        "requested_end_date": source_period["requested_end_date"],
                    },
                },
            }
        await ctx.db.commit()
        before = await snapshot_model(ctx.model, ctx.db)
        with pytest.raises(HTTPException) as refused:
            await calendar_api.undo_auto_created_calendar(
                project_id=ctx.project, model_id=ctx.model, source_id=ctx.source,
                calendar_id=calendar_id,
                body=calendar_api.CalendarUndoRequest(history_provenance=generated.history_provenance["token"]),
                current_user=_USER,
            )
        assert refused.value.status_code == 409
        assert "year caption" in refused.value.detail
        ctx.db.expire_all()
        after = await snapshot_model(ctx.model, ctx.db)
        before.pop("exported_at")
        after.pop("exported_at")
        assert after == before
        recorded_calendar = (await ctx.db.execute(select(CalendarHistoryProvenance.calendar_id).where(
            CalendarHistoryProvenance.token == token,
        ))).scalar_one()
        assert recorded_calendar == calendar_id


async def _check_history_undo_refuses_irreversible_level_pruning(run, calendar_type, legacy):
    """Bug-11806: no successful partial Undo after levels/attributes/companions were removed."""
    async with _lifecycle(run) as ctx:
        await _generate_with_date_hierarchy(ctx)
        response = await _generate(ctx, 4, calendar_type)
        token = response.history_provenance["token"]
        cal = await _calendar(ctx)
        provenance = (await ctx.db.execute(select(CalendarHistoryProvenance).where(
            CalendarHistoryProvenance.token == uuid.UUID(token),
        ))).scalar_one()
        if legacy:
            provenance.generated_metadata = {
                key: value for key, value in provenance.generated_metadata.items()
                if key != "pruned_hierarchy_levels"
            }
            await ctx.db.commit()
        before = await snapshot_model(ctx.model, ctx.db)
        with pytest.raises(HTTPException) as refused:
            await calendar_api.undo_auto_created_calendar(
                project_id=ctx.project, model_id=ctx.model, source_id=ctx.source,
                calendar_id=cal.id,
                body=calendar_api.CalendarUndoRequest(history_provenance=token),
                current_user=_USER,
            )
        assert refused.value.status_code == 409
        assert "Cannot undo" in refused.value.detail
        assert "history cannot restore" in refused.value.detail
        after = await snapshot_model(ctx.model, ctx.db)
        # Export time is not model state; every persisted definition must agree.
        before.pop("exported_at")
        after.pop("exported_at")
        assert after == before
        provenance = (await ctx.db.execute(select(CalendarHistoryProvenance).where(
            CalendarHistoryProvenance.token == uuid.UUID(token),
        ))).scalar_one()
        assert provenance.calendar_id == cal.id
        if not legacy:
            assert provenance.generated_metadata["pruned_hierarchy_levels"]


async def _check_generate_reconciles_every_alias_with_its_real_physical_schema(run, calendar_type, previous_type):
    """Bug-11807: no model alias advertises a column the rebuilt table lacks."""
    async with _lifecycle(run) as ctx:
        await _generate_with_date_hierarchy(ctx, previous_type)
        await _generate(ctx, 4, calendar_type)
        cal = await _calendar(ctx)
        async with ctx.source_engine.connect() as conn:
            physical = set((await conn.execute(text(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = :schema AND table_name = 'fin_cal'"
            ), {"schema": ctx.src})).scalars().all())
        aliases = (await ctx.db.execute(select(ModelTable.id).where(
            ModelTable.model_id == ctx.model, ModelTable.calendar_table_id == cal.id,
        ))).scalars().all()
        assert len(aliases) >= (2 if previous_type == "fiscal" else 1)
        for alias in aliases:
            advertised = set((await ctx.db.execute(select(ModelColumn.column_name).where(
                ModelColumn.model_table_id == alias,
            ))).scalars().all())
            assert advertised == physical


async def _check_generate_refuses_a_measure_using_an_obsolete_calendar_column(run, reference):
    """Bug-11807: column deletion cannot null a surviving measure's declared backing."""
    async with _lifecycle(run) as ctx:
        await _generate_with_date_hierarchy(ctx)
        half = (await ctx.db.execute(select(ModelColumn).join(ModelTable).where(
            ModelTable.model_id == ctx.model, ModelTable.table_type == "calendar",
            ModelColumn.column_name == "half_no",
        ))).scalar_one()
        measure = Measure(model_id=ctx.model, name="Half balance", **{reference: half.id})
        ctx.db.add(measure)
        await ctx.db.commit()
        measure_id, half_id = measure.id, half.id
        with pytest.raises(HTTPException) as refused:
            await _generate(ctx, 4, "iso_week")
        assert refused.value.status_code == 409
        assert "Half balance" in refused.value.detail
        await ctx.db.rollback()
        assert getattr(await ctx.db.get(Measure, measure_id), reference) == half_id
        async with ctx.source_engine.connect() as conn:
            assert (await conn.execute(text(
                f'SELECT COUNT(half_no) FROM {_q(ctx.calendar_name)}'
            ))).scalar() > 0


async def _check_failed_source_rebuild_rolls_back_column_pruning(run):
    """Bug-11807: staged metadata cleanup is committed only after a successful rebuild."""
    async with _lifecycle(run) as ctx:
        await _generate_with_date_hierarchy(ctx)
        before = await snapshot_model(ctx.model, ctx.db)
        async def fail_rebuild(*_args, **_kwargs):
            raise RuntimeError("isolated source unavailable")
        with patch.object(calendar_api, "_execute_ddl", new=fail_rebuild):
            with pytest.raises(HTTPException) as refused:
                await _generate(ctx, 4, "iso_week")
        assert refused.value.status_code == 502
        ctx.db.expire_all()
        after = await snapshot_model(ctx.model, ctx.db)
        before.pop("exported_at")
        after.pop("exported_at")
        assert after == before
        async with ctx.source_engine.connect() as conn:
            assert (await conn.execute(text(
                f'SELECT COUNT(half_no) FROM {_q(ctx.calendar_name)}'
            ))).scalar() > 0


async def _check_history_undo_refuses_irreversible_column_pruning_without_hierarchies(run):
    """Bug-11806 / Bug-11807: column pruning alone must not report a partial Undo."""
    async with _lifecycle(run) as ctx:
        await _generate(ctx, 4)
        response = await _generate(ctx, 4, "iso_week")
        cal = await _calendar(ctx)
        with pytest.raises(HTTPException) as refused:
            await calendar_api.undo_auto_created_calendar(
                project_id=ctx.project, model_id=ctx.model, source_id=ctx.source,
                calendar_id=cal.id,
                body=calendar_api.CalendarUndoRequest(history_provenance=response.history_provenance["token"]),
                current_user=_USER,
            )
        assert refused.value.status_code == 409
        assert "removed calendar columns" in refused.value.detail
        assert (await _calendar(ctx)).calendar_type == "iso_week"


async def _check_type_change_keeps_the_delete_guard_for_an_authored_hierarchy(run):
    """Bug-11724: a modeller's own use of a missing day still prevents DDL."""
    async with _lifecycle(run) as ctx:
        generated = await _generate_with_date_hierarchy(ctx)
        day_key = (await ctx.db.execute(select(HierarchyLevel.key_attribute_id).where(
            HierarchyLevel.hierarchy_id == generated.id, HierarchyLevel.time_unit == "day",
        ))).scalar_one()
        authored = HierarchyDefinition(model_id=ctx.model, name="Trading days", type="explicit")
        ctx.db.add(authored)
        await ctx.db.flush()
        ctx.db.add(HierarchyLevel(
            hierarchy_id=authored.id, name="Trading day", ordinal=0,
            key_attribute_id=day_key, key_attribute_source="physical_column",
        ))
        await ctx.db.commit()
        with pytest.raises(HTTPException) as refused:
            await _generate(ctx, 4, "retail_445")
        assert refused.value.status_code == 409
        assert "Trading days" in refused.value.detail
        await ctx.db.rollback()
        assert (await _calendar(ctx)).calendar_type == "fiscal"
        async with ctx.source_engine.connect() as conn:
            assert (await conn.execute(text(f'SELECT COUNT(day_no) FROM {_q(ctx.calendar_name)}'))).scalar() > 0


async def _check_generate_refuses_a_join_on_a_dropped_calendar_column(run, calendar_side, generated_hierarchy):
    """Bug-11766 / Bug-11895: generated levels do not authorize authored joins."""
    async with _lifecycle(run) as ctx:
        if generated_hierarchy:
            await _generate_with_date_hierarchy(ctx)
            calendar_column = await ctx.db.get(ModelColumn, (await _year_level(ctx)).key_attribute_id)
            fact_column = ModelColumn(
                model_table_id=ctx.fact_id, column_name="fiscal_year", data_type="integer",
            )
            ctx.db.add(fact_column)
            await ctx.db.flush()
            async with ctx.source_engine.begin() as conn:
                await conn.execute(text(
                    f'ALTER TABLE "{ctx.src}".sales ADD COLUMN fiscal_year integer'
                ))
            calendar_type = "retail_445"
        else:
            await _bind(ctx, date_column="business_day", year_column="fy_apr")
            calendar_column = (await ctx.db.execute(select(ModelColumn).join(ModelTable).where(
                ModelTable.model_id == ctx.model, ModelTable.table_type == "calendar",
                ModelColumn.column_name == "business_day",
            ))).scalar_one()
            fact_column = (await ctx.db.execute(select(ModelColumn).where(
                ModelColumn.model_table_id == ctx.fact_id, ModelColumn.column_name == "sale_date",
            ))).scalar_one()
            calendar_type = "fiscal"
        original_column_id, original_column_name = calendar_column.id, calendar_column.column_name
        left, right = (
            (calendar_column, fact_column) if calendar_side == "left"
            else (fact_column, calendar_column)
        )
        join_id = uuid.uuid4()
        ctx.db.add(Join(
            id=join_id, model_id=ctx.model,
            left_table_id=left.model_table_id, left_column_id=left.id,
            right_table_id=right.model_table_id, right_column_id=right.id,
        ))
        await ctx.db.commit()
        with pytest.raises(HTTPException) as refused:
            await _generate(ctx, 4, calendar_type, confirm_rebuild=True)
        assert refused.value.status_code == 409
        assert str(join_id) in refused.value.detail
        await ctx.db.rollback()
        join = await ctx.db.get(Join, join_id)
        assert getattr(join, f"{calendar_side}_column_id") == original_column_id
        async with ctx.source_engine.connect() as conn:
            assert (await conn.execute(text(
                f'SELECT COUNT("{original_column_name}") FROM {_q(ctx.calendar_name)}'
            ))).scalar() > 0


async def _check_unflagged_calendar_grain_stops_serving_old_period_totals(run):
    """Bug-11767: a flag change cannot leave old fiscal boundaries servable."""
    async with _lifecycle(run) as ctx:
        await _generate_with_date_hierarchy(ctx)
        await _build_aggregate(ctx)
        level = await _year_level(ctx)
        dimension = (await ctx.db.execute(select(Dimension).where(
            Dimension.source_column_id == level.key_attribute_id,
        ))).scalar_one()
        dimension.is_time_dim = False
        await ctx.db.commit()
        old_totals = await _accelerated_totals(ctx)
        await _generate(ctx, 7)
        agg = await _aggregate_or_none(ctx)
        assert (agg.status, agg.refresh_prior_status) == ("pending", "fresh")
        new_totals = await _source_totals(ctx)
        assert new_totals != old_totals
        await _assert_totals_agree(ctx, "unflagged calendar grain after regeneration")


async def _check_calendar_dependencies_include_uda_and_hierarchy_grains_only_on_that_calendar(run):
    """Bug-11767 / Bug-14502: use persisted dependencies and the canonical
    hierarchy vocabulary, and refuse a refresh that was already running."""
    from shared.db.models import AggregateRefreshRun
    from shared.source_updates import (
        SourceUpdatedDuringRefresh, assert_source_update_current, register_source_update_build,
    )

    async with _lifecycle(run) as ctx:
        hierarchy = await _generate_with_date_hierarchy(ctx)
        hierarchy_name = hierarchy.name
        level = await _year_level(ctx)
        key = await ctx.db.get(ModelColumn, level.key_attribute_id)
        uda = UserDefinedAttribute(
            model_id=ctx.model, table_id=key.model_table_id, name="fiscal_bucket",
            expression=f'"{key.column_name}" + 1', output_data_type="integer", validated=True,
        )
        ctx.db.add(uda)
        await ctx.db.flush()
        ctx.db.add(UserDefinedAttributeColumnRef(attribute_id=uda.id, column_id=key.id))
        ctx.db.add(Dimension(
            model_id=ctx.model, name="bucket", user_defined_attribute_id=uda.id,
            is_time_dim=False,
        ))
        # A second calendar's time flag must not make it depend on this one.
        other = CalendarTable(
            data_source_id=ctx.source, table_name=f"{ctx.src}.other_dates", dialect="postgresql",
            calendar_type="standard", date_column="date_key", year_column="year_no",
        )
        ctx.db.add(other)
        await ctx.db.flush()
        other_table = ModelTable(
            model_id=ctx.model, source_id=ctx.source, physical_name=other.table_name,
            alias="other_calendar", display_name="Other calendar",
            calendar_table_id=other.id, table_type="calendar",
        )
        ctx.db.add(other_table)
        await ctx.db.flush()
        other_key = ModelColumn(model_table_id=other_table.id, column_name="year_no", data_type="integer")
        ctx.db.add(other_key)
        await ctx.db.flush()
        ctx.db.add(Dimension(model_id=ctx.model, name="other_year", source_column_id=other_key.id, is_time_dim=True))
        grains = ["bucket", f"{hierarchy_name}.Fiscal Year", f"{hierarchy_name}.Fiscal Half", "other_year"]
        aggregates = [AggregateDefinition(
            model_id=ctx.model, target_id=ctx.target, physical_table_name=f"a_{i}",
            target_schema=ctx.src, status="fresh", grain=[grain],
        ) for i, grain in enumerate(grains)]
        # A refresh of this one is running: the pending guard holds it and its
        # build registered the model generation before reading the calendar.
        refreshing = AggregateDefinition(
            model_id=ctx.model, target_id=ctx.target, physical_table_name="a_refreshing",
            target_schema=ctx.src, status="pending", refresh_prior_status="fresh",
            grain=[f"{hierarchy_name}.Fiscal Year"],
        )
        ctx.db.add_all([*aggregates, refreshing])
        await ctx.db.flush()
        refresh_run = AggregateRefreshRun(
            aggregate_definition_id=refreshing.id, refresh_mode="full", status="running",
        )
        ctx.db.add(refresh_run)
        await ctx.db.flush()
        build_epoch = await register_source_update_build(
            ctx.db, refreshing, ctx.model, refresh_run.id, None, None,
        )
        ids = [agg.id for agg in aggregates]
        refreshing_id = refreshing.id
        await _generate(ctx, 7)
        ctx.db.expire_all()
        rows = [await ctx.db.get(AggregateDefinition, agg_id) for agg_id in ids]
        assert [agg.status for agg in rows] == ["pending", "pending", "pending", "fresh"]
        assert [agg.refresh_prior_status for agg in rows] == ["fresh", "fresh", "fresh", None]
        assert [agg.is_stale for agg in rows] == [True, True, True, False]
        assert rows[3].source_update_epoch is None
        refreshing = await ctx.db.get(AggregateDefinition, refreshing_id)
        assert (refreshing.status, refreshing.refresh_prior_status) == ("pending", "fresh")
        assert refreshing.is_stale
        # The running refresh read the old calendar; its finalization is refused.
        await acquire_model_definition_lock(ctx.db, ctx.model)
        with pytest.raises(SourceUpdatedDuringRefresh):
            await assert_source_update_current(
                ctx.db, AggregateDefinition, refreshing_id, ctx.model, build_epoch, full=True,
            )
        await ctx.db.rollback()


async def _check_removed_generated_level_grain_is_invalidated_before_pruning(run):
    """Bug-11767: removing a grain definition cannot hide its stale aggregate."""
    async with _lifecycle(run) as ctx:
        hierarchy = await _generate_with_date_hierarchy(ctx)
        aggregate = AggregateDefinition(
            model_id=ctx.model, target_id=ctx.target, physical_table_name="half_totals",
            target_schema=ctx.src, status="fresh", grain=[f"{hierarchy.name}.Fiscal Half"],
        )
        ctx.db.add(aggregate)
        await ctx.db.commit()
        aggregate_id = aggregate.id
        await _generate(ctx, 4, "iso_week")
        ctx.db.expire_all()
        aggregate = await ctx.db.get(AggregateDefinition, aggregate_id)
        assert (aggregate.status, aggregate.refresh_prior_status) == ("pending", "fresh")


async def _check_expression_batch_hierarchy_tracks_the_selected_calendar_and_warns_on_change(run, calendar_type):
    """Bug-11768 / Bug-11797: expression calendars participate in warning and health follow-up."""
    async with _lifecycle(run) as ctx:
        hierarchy = await _generate_with_date_hierarchy(ctx, calendar_type)
        hierarchy_id, hierarchy_name = hierarchy.id, hierarchy.name
        cal = await _calendar(ctx)
        hierarchy = await ctx.db.get(HierarchyDefinition, hierarchy_id)
        assert hierarchy.date_config["calendar_table_id"] == str(cal.id)
        levels = (await ctx.db.execute(select(HierarchyLevel).where(
            HierarchyLevel.hierarchy_id == hierarchy_id,
        ))).scalars().all()
        assert {level.key_attribute_source for level in levels} == {"user_defined_attribute"}
        # No calendar alias join is needed by the expression path.
        assert not (await ctx.db.execute(select(Join.id).where(Join.model_id == ctx.model))).scalars().all()
        original_config = dict(hierarchy.date_config)
        calendar_id = cal.id
        mappings = {name: getattr(cal, name) for name in calendar_api._CALENDAR_COLUMN_FIELDS}
        async with ctx.source_engine.begin() as conn:
            await conn.execute(text(
                f'ALTER TABLE {_q(ctx.calendar_name)} ADD COLUMN other_date date'
            ))
            await conn.execute(text(f'UPDATE {_q(ctx.calendar_name)} SET other_date = date_key'))
        await _bind(ctx, calendar_type=calendar_type, **{**mappings, "date_column": "other_date"})
        assert (await _hierarchy(ctx)).date_config == original_config
        response = await calendar_api.update_calendar(
            **_route(ctx), calendar_id=calendar_id,
            body=calendar_api.CalendarUpdateRequest(calendar_type="fiscal"),
            current_user=_USER,
        )
        assert any(hierarchy_name in warning and f"built for the calendar type '{calendar_type}'" in warning
                   for warning in response.warnings), response.warnings
        ctx.db.expire_all()
        hierarchy = await ctx.db.get(HierarchyDefinition, hierarchy_id)
        assert hierarchy.calendar_type == calendar_type
        assert "calendar_type_mismatch" in {
            issue["issue_type"] for issue in await _check_hierarchy_health(ctx.db, hierarchy)
        }


async def _check_generate_undo_refuses_rebuilt_source_rows_without_prior_provenance(run):
    """PER17-001: bound source rows are not restored by a metadata-only Undo."""
    async with _lifecycle(run) as ctx:
        async with ctx.source_engine.begin() as connection:
            await connection.execute(text(
                f'ALTER TABLE {_q(ctx.calendar_name)} ADD COLUMN date_key date'
            ))
            await connection.execute(text(
                f'UPDATE {_q(ctx.calendar_name)} SET date_key = business_day'
            ))
        await _bind(ctx, calendar_type="standard", fiscal_year_start_month=1, date_column="date_key")
        generated = await _generate(ctx, 1, "standard", confirm_rebuild=True)
        after_generate = await snapshot_model(ctx.model, ctx.db)
        after_generate.pop("exported_at")
        async with ctx.source_engine.connect() as conn:
            physical_after_generate = (await conn.execute(text(
                f'SELECT to_jsonb(c) FROM {_q(ctx.calendar_name)} c ORDER BY date_key'
            ))).scalars().all()
        with pytest.raises(HTTPException) as refused:
            await calendar_api.undo_auto_created_calendar(
                project_id=ctx.project, model_id=ctx.model, source_id=ctx.source,
                calendar_id=(await _calendar(ctx)).id,
                body=calendar_api.CalendarUndoRequest(
                    history_provenance=generated.history_provenance["token"],
                ), current_user=_USER,
            )
        assert refused.value.status_code == 409
        assert "physical period rebuild" in refused.value.detail
        await ctx.db.rollback()
        after_refusal = await snapshot_model(ctx.model, ctx.db)
        after_refusal.pop("exported_at")
        assert after_refusal == after_generate
        async with ctx.source_engine.connect() as conn:
            physical_after_refusal = (await conn.execute(text(
                f'SELECT to_jsonb(c) FROM {_q(ctx.calendar_name)} c ORDER BY date_key'
            ))).scalars().all()
        assert physical_after_refusal == physical_after_generate


async def _check_generate_undo_refuses_later_dependency_on_created_period_column(run):
    async with _lifecycle(run) as ctx:
        async with ctx.source_engine.begin() as connection:
            await connection.execute(text(
                f'ALTER TABLE {_q(ctx.calendar_name)} ADD COLUMN date_key date'
            ))
            await connection.execute(text(
                f'UPDATE {_q(ctx.calendar_name)} SET date_key = business_day'
            ))
        await _bind(ctx, calendar_type="standard", fiscal_year_start_month=1, date_column="date_key")
        generated = await _generate(ctx, 1, "standard", confirm_rebuild=True)
        spine = (await ctx.db.execute(select(ModelTable).where(
            ModelTable.model_id == ctx.model, ModelTable.table_type == "calendar",
        ))).scalar_one()
        created = (await ctx.db.execute(select(ModelColumn).where(
            ModelColumn.model_table_id == spine.id, ModelColumn.column_name == "year_no",
        ))).scalar_one()
        ctx.db.add(Dimension(
            model_id=ctx.model, name="Later authored year", source_column_id=created.id,
        ))
        await ctx.db.commit()
        with pytest.raises(HTTPException) as refused:
            await calendar_api.undo_auto_created_calendar(
                project_id=ctx.project, model_id=ctx.model, source_id=ctx.source,
                calendar_id=(await _calendar(ctx)).id,
                body=calendar_api.CalendarUndoRequest(
                    history_provenance=generated.history_provenance["token"],
                ),
                current_user=_USER,
            )
        assert refused.value.status_code == 409
        assert "later dependencies" in refused.value.detail
        await ctx.db.rollback()
        assert await ctx.db.get(Dimension, (await ctx.db.execute(select(Dimension.id).where(
            Dimension.name == "Later authored year",
        ))).scalar_one()) is not None


async def _check_per17_001_undo_refuses_incompatible_physical_period_state(run, scenario):
    """Compare actual source rows/totals: metadata Undo cannot restore DDL output."""
    async with _lifecycle(run) as ctx:
        period_columns = ", ".join(_q(name) for name in ("date_key", "year_no", "month_no"))

        async def source_state():
            async with ctx.source_engine.connect() as conn:
                rows = (await conn.execute(text(
                    f"SELECT {period_columns} FROM {_q(ctx.calendar_name)} ORDER BY date_key"
                ))).all()
                totals = (await conn.execute(text(
                    f"SELECT year_no, COUNT(*) FROM {_q(ctx.calendar_name)} "
                    "GROUP BY year_no ORDER BY year_no"
                ))).all()
                return rows, totals

        april = await _generate(ctx, 4)
        april_state = await source_state()
        if scenario == "fiscal_start":
            generated = await _generate(ctx, 7)
        else:
            generated = await calendar_api.auto_create_calendar(
                project_id=ctx.project, model_id=ctx.model, source_id=ctx.source,
                body=calendar_api.CalendarAutoCreateRequest(
                    table_name=ctx.calendar_name, calendar_type="fiscal",
                    fiscal_year_start_month=4, start_date=date(2024, 1, 1),
                    end_date=date(2025, 12, 31),
                    **{field: getattr(april, field) for field in calendar_api._CALENDAR_COLUMN_FIELDS},
                ), current_user=_USER,
            )
        rebuilt_state = await source_state()
        assert rebuilt_state != april_state
        with pytest.raises(HTTPException) as refused:
            await calendar_api.undo_auto_created_calendar(
                project_id=ctx.project, model_id=ctx.model, source_id=ctx.source,
                calendar_id=generated.id,
                body=calendar_api.CalendarUndoRequest(
                    history_provenance=generated.history_provenance["token"],
                ), current_user=_USER,
            )
        assert refused.value.status_code == 409
        assert "physical period rebuild" in refused.value.detail
        await ctx.db.rollback()
        assert await source_state() == rebuilt_state


async def _check_per17_004_undo_refuses_authored_display_column_dependency_atomically(run):
    """The hierarchy display attribute consumer blocks before Undo mutates metadata."""
    async with _lifecycle(run) as ctx:
        first = await _generate(ctx, 4)
        cal = await _calendar(ctx)
        alias = ModelTable(
            model_id=ctx.model, source_id=ctx.source, table_type="dim_detail",
            physical_name=ctx.calendar_name, alias="authored_calendar_alias",
            display_name="Authored calendar alias", calendar_table_id=cal.id,
        )
        ctx.db.add(alias)
        await ctx.db.flush()
        authored_key = (await ctx.db.execute(select(ModelColumn).where(
            ModelColumn.model_table_id == ctx.fact_id, ModelColumn.column_name == "sale_date",
        ))).scalar_one()
        authored = HierarchyDefinition(
            model_id=ctx.model, name="Authored display", type="explicit",
            dimension_kind="time", date_config=None,
        )
        ctx.db.add(authored)
        await ctx.db.flush()
        authored_level = HierarchyLevel(
            hierarchy_id=authored.id, name="Authored", ordinal=0,
            key_attribute_id=authored_key.id, key_attribute_source="physical_column",
        )
        ctx.db.add(authored_level)
        await ctx.db.commit()
        generated = await _generate(ctx, 4)
        provenance = (await ctx.db.execute(select(CalendarHistoryProvenance).where(
            CalendarHistoryProvenance.token == uuid.UUID(generated.history_provenance["token"]),
        ))).scalar_one()
        created_reused = [
            row for row in provenance.generated_metadata["calendar_alias_columns"]
            if row.get("created") and row.get("model_table_id") == str(alias.id)
        ]
        assert created_reused
        column = await ctx.db.get(ModelColumn, uuid.UUID(created_reused[0]["id"]))
        display = HierarchyLevelAttribute(
            level_id=authored_level.id, attribute_id=column.id,
            attribute_source="physical_column", role="display",
        )
        ctx.db.add(display)
        await ctx.db.commit()
        before = await snapshot_model(ctx.model, ctx.db)
        before.pop("exported_at")
        with pytest.raises(HTTPException) as refused:
            await calendar_api.undo_auto_created_calendar(
                project_id=ctx.project, model_id=ctx.model, source_id=ctx.source,
                calendar_id=cal.id,
                body=calendar_api.CalendarUndoRequest(
                    history_provenance=generated.history_provenance["token"],
                ), current_user=_USER,
            )
        assert refused.value.status_code == 409
        assert "hierarchy_level_attributes" in refused.value.detail
        await ctx.db.rollback()
        after = await snapshot_model(ctx.model, ctx.db)
        after.pop("exported_at")
        assert after == before
        assert await ctx.db.get(ModelColumn, column.id) is not None
        assert await ctx.db.get(HierarchyLevelAttribute, display.id) is not None


async def _check_per17_005_batch_alias_preserves_hidden_calendar_column_metadata(run):
    """Batch companion aliases keep canonical hidden flag/reason in catalogue metadata."""
    async with _lifecycle(run) as ctx:
        await _generate_with_date_hierarchy(ctx)
        cal = await _calendar(ctx)
        spine = (await ctx.db.execute(select(ModelTable).where(
            ModelTable.model_id == ctx.model, ModelTable.table_type == "calendar",
        ))).scalar_one()
        canonical = (await ctx.db.execute(select(ModelColumn).where(
            ModelColumn.model_table_id == spine.id, ModelColumn.column_name == "year_no",
        ))).scalar_one()
        canonical.is_hidden = True
        canonical.hidden_reason = "hidden by test"
        second_date = ModelColumn(
            model_table_id=ctx.fact_id, column_name="settled_date", data_type="date",
        )
        ctx.db.add(second_date)
        await ctx.db.flush()
        async with ctx.source_engine.begin() as conn:
            await conn.execute(text(f'ALTER TABLE "{ctx.src}".sales ADD COLUMN settled_date date'))
            await conn.execute(text(f'UPDATE "{ctx.src}".sales SET settled_date = sale_date'))
        await ctx.db.commit()
        await hierarchies_api.batch_create_date_hierarchies(
            project_id=ctx.project, model_id=ctx.model,
            body=HierarchyBatchDateRequest(
                calendar_table_id=spine.id, column_ids=[second_date.id],
            ), current_user=_USER,
        )
        alias_id = (await ctx.db.execute(select(Join.right_table_id).where(
            Join.model_id == ctx.model, Join.left_column_id == second_date.id,
        ))).scalar_one()
        copied = (await ctx.db.execute(select(ModelColumn).where(
            ModelColumn.model_table_id == alias_id, ModelColumn.column_name == "year_no",
        ))).scalar_one()
        assert copied.alias_of_column_id == canonical.id
        joins = (await ctx.db.scalars(select(Join).where(Join.left_table_id == ctx.fact_id))).all()
        assert len({j.right_table_id for j in joins}) == len({j.right_column_id for j in joins}) == 2
        assert copied.is_hidden is True
        assert copied.hidden_reason == "hidden by test"



async def _calendar_rows(ctx, *, include_label=False):
    columns = "date_key, year_no, year_label" if include_label else "date_key, year_no"
    async with ctx.source_engine.connect() as conn:
        return (await conn.execute(text(
            f"SELECT {columns} FROM {_q(ctx.calendar_name)} ORDER BY date_key"
        ))).all()


async def _check_new_calendar_undo_uses_owned_metadata_and_leaves_source_rows(run):
    async with _lifecycle(run) as ctx:
        before_model = await snapshot_model(ctx.model, ctx.db)
        before_model.pop("exported_at")
        generated = await _generate(ctx, 4)
        source_after_generate = await _calendar_rows(ctx)
        await calendar_api.undo_auto_created_calendar(
            project_id=ctx.project, model_id=ctx.model, source_id=ctx.source,
            calendar_id=generated.id,
            body=calendar_api.CalendarUndoRequest(
                history_provenance=generated.history_provenance["token"],
            ), current_user=_USER,
        )
        ctx.db.expire_all()
        after_model = await snapshot_model(ctx.model, ctx.db)
        after_model.pop("exported_at")
        assert after_model == before_model
        assert await _calendar_rows(ctx) == source_after_generate
        assert await ctx.db.get(CalendarTable, generated.id) is None


async def _check_existing_calendar_undo_uses_owned_metadata_when_physical_state_matches(run):
    async with _lifecycle(run) as ctx:
        first = await _generate(ctx, 4)
        first_record_id = (await ctx.db.execute(select(CalendarHistoryProvenance.id).where(
            CalendarHistoryProvenance.token == uuid.UUID(first.history_provenance["token"]),
        ))).scalar_one()
        spine_id = await ctx.db.scalar(select(ModelTable.id).where(ModelTable.table_type == "calendar"))
        await hierarchies_api.batch_create_date_hierarchies(
            project_id=ctx.project, model_id=ctx.model, current_user=_USER,
            body=HierarchyBatchDateRequest(calendar_table_id=spine_id),
        )

        async def companion_links():
            return dict((await ctx.db.execute(select(ModelColumn.id, ModelColumn.alias_of_column_id).join(
                ModelTable
            ).where(ModelTable.calendar_table_id == first.id, ModelTable.id != spine_id))).all())

        links = await companion_links()
        assert links and all(links.values())
        before_model = await snapshot_model(ctx.model, ctx.db)
        before_model.pop("exported_at")
        source_before = await _calendar_rows(ctx)
        second = await _generate(ctx, 4)
        regenerated = await companion_links()
        assert links.items() <= regenerated.items() and all(regenerated.values())
        provenance = (await ctx.db.execute(select(CalendarHistoryProvenance).where(
            CalendarHistoryProvenance.token == uuid.UUID(second.history_provenance["token"]),
        ))).scalar_one()
        assert provenance.generated_metadata["calendar_created"] is False
        assert provenance.generated_metadata["source_period_provenance"]["previous_period"]["history_id"] == str(
            first_record_id
        )
        await calendar_api.undo_auto_created_calendar(
            project_id=ctx.project, model_id=ctx.model, source_id=ctx.source,
            calendar_id=second.id,
            body=calendar_api.CalendarUndoRequest(
                history_provenance=second.history_provenance["token"],
            ), current_user=_USER,
        )
        ctx.db.expire_all()
        after_model = await snapshot_model(ctx.model, ctx.db)
        after_model.pop("exported_at")
        assert after_model == before_model
        assert await _calendar_rows(ctx) == source_before
        assert await companion_links() == links
        await _bind(ctx, **{field: getattr(second, field) for field in calendar_api._CALENDAR_COLUMN_FIELDS},
                    history_provenance=second.history_provenance["token"])
        replayed = await companion_links()
        assert links.items() <= replayed.items()
        assert set(replayed.values()) == set(regenerated.values())


async def _check_new_calendar_undo_refuses_later_authored_alias_or_join_atomically(run, later_dependency):
    async with _lifecycle(run) as ctx:
        generated = await _generate(ctx, 4)
        spine = (await ctx.db.execute(select(ModelTable).where(
            ModelTable.model_id == ctx.model,
            ModelTable.calendar_table_id == generated.id,
            ModelTable.table_type == "calendar",
        ))).scalar_one()
        if later_dependency == "alias":
            authored = ModelTable(
                model_id=ctx.model, source_id=ctx.source, table_type="dim_detail",
                physical_name=ctx.calendar_name, alias="authored_after_generate",
                display_name="Authored calendar alias", calendar_table_id=generated.id,
            )
            ctx.db.add(authored)
        else:
            sale_date = (await ctx.db.execute(select(ModelColumn).where(
                ModelColumn.model_table_id == ctx.fact_id,
                ModelColumn.column_name == "sale_date",
            ))).scalar_one()
            date_key = (await ctx.db.execute(select(ModelColumn).where(
                ModelColumn.model_table_id == spine.id,
                ModelColumn.column_name == "date_key",
            ))).scalar_one()
            authored = Join(
                model_id=ctx.model, left_table_id=ctx.fact_id, right_table_id=spine.id,
                left_column_id=sale_date.id, right_column_id=date_key.id,
                join_type="left", cardinality="many_to_one",
            )
            ctx.db.add(authored)
        await ctx.db.commit()
        before = await snapshot_model(ctx.model, ctx.db)
        before.pop("exported_at")
        physical_before = await _calendar_rows(ctx)
        with pytest.raises(HTTPException) as refused:
            await calendar_api.undo_auto_created_calendar(
                project_id=ctx.project, model_id=ctx.model, source_id=ctx.source,
                calendar_id=generated.id,
                body=calendar_api.CalendarUndoRequest(
                    history_provenance=generated.history_provenance["token"],
                ), current_user=_USER,
            )
        assert refused.value.status_code == 409
        assert "non-generated" in refused.value.detail
        await ctx.db.rollback()
        after = await snapshot_model(ctx.model, ctx.db)
        after.pop("exported_at")
        assert after == before
        assert await _calendar_rows(ctx) == physical_before
        assert await ctx.db.get(type(authored), authored.id) is not None


async def _check_legacy_calendar_history_without_ownership_refuses_without_deletion(run):
    async with _lifecycle(run) as ctx:
        generated = await _generate(ctx, 4)
        provenance = (await ctx.db.execute(select(CalendarHistoryProvenance).where(
            CalendarHistoryProvenance.token == uuid.UUID(generated.history_provenance["token"]),
        ))).scalar_one()
        ownership_keys = {
            "calendar_created", "generated_model_table_ids", "generated_hierarchy_ids",
            "generated_join_ids", "generated_uda_ids", "generated_dimension_ids",
            "reused_model_tables",
        }
        provenance_id = provenance.id
        provenance.generated_metadata = {
            key: value for key, value in provenance.generated_metadata.items()
            if key not in ownership_keys and key != "source_period_provenance"
        }
        await ctx.db.commit()
        before = await snapshot_model(ctx.model, ctx.db)
        before.pop("exported_at")
        physical_before = await _calendar_rows(ctx)
        with pytest.raises(HTTPException) as refused:
            await calendar_api.undo_auto_created_calendar(
                project_id=ctx.project, model_id=ctx.model, source_id=ctx.source,
                calendar_id=generated.id,
                body=calendar_api.CalendarUndoRequest(
                    history_provenance=generated.history_provenance["token"],
                ), current_user=_USER,
            )
        assert refused.value.status_code == 409
        assert "ownership provenance is incomplete" in refused.value.detail
        await ctx.db.rollback()
        after = await snapshot_model(ctx.model, ctx.db)
        after.pop("exported_at")
        assert after == before
        assert await _calendar_rows(ctx) == physical_before
        assert (await ctx.db.get(CalendarHistoryProvenance, provenance_id)).calendar_id == generated.id


async def _check_calendar_history_read_failure_precedes_source_ddl(run):
    async with _lifecycle(run) as ctx:
        await _generate(ctx, 4)
        source_before = await _calendar_rows(ctx)
        original_execute = ctx.db.execute
        ddl_call = AsyncMock(wraps=calendar_api._execute_ddl)
        attempted_read = False

        async def fail_bounded_history_read(statement, *args, **kwargs):
            nonlocal attempted_read
            if _is_bounded_calendar_history_lookup(statement):
                attempted_read = True
                raise RuntimeError("injected tenant provenance read failure")
            return await original_execute(statement, *args, **kwargs)

        with (
            patch.object(ctx.db, "execute", new=fail_bounded_history_read),
            patch.object(calendar_api, "_execute_ddl", new=ddl_call),
        ):
            with pytest.raises(HTTPException) as refused:
                await _generate(ctx, 7)
        assert attempted_read is True
        assert refused.value.status_code == 500
        assert "no changes were made to the source" in refused.value.detail
        ddl_call.assert_not_awaited()
        await ctx.db.rollback()
        assert await _calendar_rows(ctx) == source_before


async def _check_calendar_metadata_commit_failure_is_reported_after_source_rebuild(run):
    async with _lifecycle(run) as ctx:
        await _generate(ctx, 4)
        source_before = await _calendar_rows(ctx)
        original_commit = ctx.db.commit
        source_write = AsyncMock(wraps=calendar_api._execute_ddl)
        failed_commit = AsyncMock(side_effect=RuntimeError("injected tenant commit failure"))

        async def commit():
            if source_write.await_count:
                await failed_commit()
            else:
                await original_commit()

        with (
            patch.object(calendar_api, "_execute_ddl", new=source_write),
            patch.object(ctx.db, "commit", new=commit),
        ):
            with pytest.raises(HTTPException) as refused:
                await _generate(ctx, 7)
        failed_commit.assert_awaited_once()
        assert refused.value.status_code == 500
        assert "source calendar table was rebuilt" in refused.value.detail
        await ctx.db.rollback()
        source_after = await _calendar_rows(ctx)
        assert source_after != source_before
        assert (await _calendar(ctx)).fiscal_year_start_month == 4


async def _check_calendar_undo_refuses_fiscal_label_format_mismatch(run):
    async with _lifecycle(run) as ctx:
        await set_setting(
            FISCAL_YEAR_LABEL_SETTING, {"format": "start_year"}, actor="test",
            tenant_session=ctx.db, tenant_id="acme", tenant_scope=True,
        )
        first = await _generate(ctx, 4)
        labels_before = await _calendar_rows(ctx, include_label=True)
        await set_setting(
            FISCAL_YEAR_LABEL_SETTING, {"format": "span_fy"}, actor="test",
            tenant_session=ctx.db, tenant_id="acme", tenant_scope=True,
        )
        second = await _generate(ctx, 4)
        labels_after = await _calendar_rows(ctx, include_label=True)
        assert labels_after != labels_before
        with pytest.raises(HTTPException) as refused:
            await calendar_api.undo_auto_created_calendar(
                project_id=ctx.project, model_id=ctx.model, source_id=ctx.source,
                calendar_id=second.id,
                body=calendar_api.CalendarUndoRequest(
                    history_provenance=second.history_provenance["token"],
                ), current_user=_USER,
            )
        assert refused.value.status_code == 409
        assert "incompatible physical period rebuild" in refused.value.detail
        await ctx.db.rollback()
        assert await _calendar_rows(ctx, include_label=True) == labels_after
        assert first.id == second.id


async def _check_calendar_generate_history_summary_and_lookup_are_bounded(run):
    async with _lifecycle(run) as ctx:
        previous_sizes = []
        first = await _generate(ctx, 4)
        for _ in range(5):
            generated = await _generate(ctx, 4)
            record = (await ctx.db.execute(select(CalendarHistoryProvenance).where(
                CalendarHistoryProvenance.token == uuid.UUID(generated.history_provenance["token"]),
            ))).scalar_one()
            summary = record.generated_metadata["source_period_provenance"]
            assert "previous_period" not in (summary.get("previous_period") or {})
            previous_sizes.append(len(json.dumps(summary["previous_period"], sort_keys=True)))
        query_sql = []
        original_execute = ctx.db.execute

        async def count_bounded_lookup(statement, *args, **kwargs):
            if _is_bounded_calendar_history_lookup(statement):
                query_sql.append(str(statement).lower())
            return await original_execute(statement, *args, **kwargs)

        with patch.object(ctx.db, "execute", new=count_bounded_lookup):
            generated = await _generate(ctx, 4)
        record = (await ctx.db.execute(select(CalendarHistoryProvenance).where(
            CalendarHistoryProvenance.token == uuid.UUID(generated.history_provenance["token"]),
        ))).scalar_one()
        summary = record.generated_metadata["source_period_provenance"]
        # Bug-13236: the check phase and the attach phase each read the previous
        # summary once, through the same bounded lookup.
        assert len(query_sql) == 2
        assert all("limit" in sql and "previous_period" not in sql for sql in query_sql)
        assert summary["previous_period"]["history_id"]
        assert "previous_period" not in summary["previous_period"]
        previous_sizes.append(len(json.dumps(summary["previous_period"], sort_keys=True)))
        assert len(set(previous_sizes)) == 1
        assert first.history_provenance["token"] != generated.history_provenance["token"]


async def _check_f1_superseded_generate_cannot_undo_current_calendar(run, stale_generation):
    """F1: A -> A -> B cannot apply either A inverse to physical B."""
    async with _lifecycle(run) as ctx:
        generations = [await _generate(ctx, 4), await _generate(ctx, 4)]
        current = await _generate(ctx, 7)
        before = await snapshot_model(ctx.model, ctx.db)
        before.pop("exported_at")
        source_before = await _calendar_rows(ctx)
        tokens_before = (await ctx.db.execute(select(
            CalendarHistoryProvenance.token, CalendarHistoryProvenance.calendar_id,
        ).where(CalendarHistoryProvenance.model_id == ctx.model))).all()
        with pytest.raises(HTTPException) as refused:
            await calendar_api.undo_auto_created_calendar(
                project_id=ctx.project, model_id=ctx.model, source_id=ctx.source,
                calendar_id=current.id,
                body=calendar_api.CalendarUndoRequest(
                    history_provenance=generations[stale_generation].history_provenance["token"],
                ), current_user=_USER,
            )
        assert refused.value.status_code == 409
        assert "superseded" in refused.value.detail
        await ctx.db.rollback()
        ctx.db.expire_all()
        after = await snapshot_model(ctx.model, ctx.db)
        after.pop("exported_at")
        assert after == before
        assert await _calendar_rows(ctx) == source_before
        assert (await ctx.db.execute(select(
            CalendarHistoryProvenance.token, CalendarHistoryProvenance.calendar_id,
        ).where(CalendarHistoryProvenance.model_id == ctx.model))).all() == tokens_before


async def _check_f5_legacy_calendar_hierarchy_requires_explicit_repair(run, restored):
    """F5: an older hierarchy cannot silently miss captions or lose authored keys."""
    from shared.model_snapshot.rehydrator import rehydrate_into_live, RehydrationMode
    from shared.db.models import FactGroup, FactGroupTableBinding
    from src.api import joins as joins_api

    async with _lifecycle(run) as ctx:
        group = FactGroup(model_id=ctx.model, name="Facts", slug="facts")
        ctx.db.add(group)
        await ctx.db.flush()
        ctx.db.add(FactGroupTableBinding(fact_group_id=group.id, model_table_id=ctx.fact_id))
        await ctx.db.commit()
        hierarchy = await _generate_with_date_hierarchy(ctx)
        hierarchy.date_config = {
            key: value for key, value in hierarchy.date_config.items()
            if key not in {"generated_level_keys", "generated_dimension_ids"}
        }
        await ctx.db.commit()
        if restored:
            older = await snapshot_model(ctx.model, ctx.db)
            older["schema_version"] = 15
            await rehydrate_into_live(ctx.model, older, ctx.db, mode=RehydrationMode.RESTORE)
            await ctx.db.commit()
        before = await snapshot_model(ctx.model, ctx.db)
        before.pop("exported_at")
        source_before = await _calendar_rows(ctx)
        with pytest.raises(HTTPException) as refused:
            await _generate(ctx, 4)
        assert refused.value.status_code == 409
        assert "predates per-level generation provenance" in refused.value.detail
        assert "Date intelligence" in refused.value.detail
        ctx.db.expire_all()
        after = await snapshot_model(ctx.model, ctx.db)
        after.pop("exported_at")
        assert after == before
        assert await _calendar_rows(ctx) == source_before

        restored_hierarchy = await _hierarchy(ctx)
        await hierarchies_api.delete_hierarchy(
            project_id=ctx.project, model_id=ctx.model,
            hierarchy_id=restored_hierarchy.id, current_user=_USER,
        )
        # Retained companion fields keep their alias and association join.
        # Removing that reviewed join makes the fact date selectable again.
        retained_joins = (await ctx.db.execute(select(Join.id).join(
            ModelTable, ModelTable.id == Join.right_table_id,
        ).where(Join.left_table_id == ctx.fact_id, ModelTable.calendar_table_id.is_not(None)))).scalars().all()
        with patch.object(joins_api, "get_tenant_db", new=hierarchies_api.get_tenant_db):
            for join_id in retained_joins:
                await joins_api.delete_join(
                    project_id=ctx.project, model_id=ctx.model, join_id=join_id, current_user=_USER,
                )
        repaired = await _generate_with_date_hierarchy(ctx)
        assert repaired.date_config["generated_level_keys"]
        await _generate(ctx, 4)
        year = (await ctx.db.execute(select(HierarchyLevel).where(
            HierarchyLevel.hierarchy_id == repaired.id, HierarchyLevel.time_unit == "year",
        ))).scalar_one()
        captions = (await ctx.db.execute(select(HierarchyLevelAttribute).where(
            HierarchyLevelAttribute.level_id == year.id, HierarchyLevelAttribute.role == "display",
        ))).scalars().all()
        assert len(captions) == 1
        assert (await ctx.db.get(ModelColumn, captions[0].attribute_id)).column_name == "year_label"


async def _check_f1_consecutive_current_generate_undos_restore_the_history_stack(run):
    """F1: refusing stale tokens must still allow Undo in reverse action order."""
    async with _lifecycle(run) as ctx:
        first = await _generate(ctx, 4)
        second = await _generate(ctx, 4)
        rows = await _calendar_rows(ctx)
        for generated in [second, first]:
            await calendar_api.undo_auto_created_calendar(
                project_id=ctx.project, model_id=ctx.model, source_id=ctx.source,
                calendar_id=generated.id,
                body=calendar_api.CalendarUndoRequest(history_provenance=generated.history_provenance["token"]),
                current_user=_USER,
            )
        assert await ctx.db.get(CalendarTable, first.id) is None
        assert await _calendar_rows(ctx) == rows


def _snapshot_definition(snapshot):
    return {key: value for key, value in snapshot.items() if key != "exported_at"}


async def _check_failed_period_edit_preserves_previous_calendar(run, entry, change, failure):
    """F1: source range and DDL errors cannot publish inconsistent period metadata."""
    async with _lifecycle(run) as ctx:
        generated = await _generate(ctx, 4)
        before = await snapshot_model(ctx.model, ctx.db)
        async with ctx.source_engine.connect() as source:
            rows_before = (await source.execute(text(f'SELECT * FROM {_q(ctx.calendar_name)} ORDER BY date_key'))).all()
        updates = ({"fiscal_year_start_month": 7} if change == "fiscal" else {"calendar_type": "iso_week"})
        failing = ("_introspect_batch_via_router" if failure == "probe" else "_execute_ddl")
        with patch.object(calendar_api, failing, new=AsyncMock(side_effect=HTTPException(502, "injected source failure"))):
            with pytest.raises(HTTPException) as refused:
                if entry == "update":
                    await calendar_api.update_calendar(**_route(ctx), calendar_id=generated.id,
                        body=calendar_api.CalendarUpdateRequest(**updates), current_user=_USER)
                else:
                    await _bind(ctx, date_column="date_key", year_column="year_no", month_column="month_no",
                        year_caption_column=None if change == "type" else "year_label", **updates)
        assert refused.value.status_code == 502
        await ctx.db.rollback()
        assert _snapshot_definition(await snapshot_model(ctx.model, ctx.db)) == _snapshot_definition(before)
        async with ctx.source_engine.connect() as source:
            assert (await source.execute(text(f'SELECT * FROM {_q(ctx.calendar_name)} ORDER BY date_key'))).all() == rows_before


async def _published_reader(ctx, slug, connection_id, name="fin_cal", **source_settings):
    engine = ctx.connection.connection_type
    reader = Model(project_id=ctx.project, slug=slug, display_name=slug, seed=uuid.uuid4().hex)
    ctx.db.add(reader)
    await ctx.db.flush()
    reader_source = DataSource(
        model_id=reader.id, project_connection_id=connection_id, source_type=engine,
        display_name=f"{slug} source", **source_settings,
    )
    reader_target = DataTarget(
        model_id=reader.id, project_connection_id=connection_id, target_type=engine,
        display_name=f"{slug} target",
    )
    ctx.db.add_all([reader_source, reader_target])
    await ctx.db.flush()
    ctx.db.add(ModelTable(
        model_id=reader.id, source_id=reader_source.id, physical_name=name,
        alias="calendar", display_name="Calendar", table_type="dim_detail",
    ))
    await ctx.db.flush()
    version = ModelVersion(
        model_id=reader.id, version_number=1,
        snapshot_json=await snapshot_model(reader.id, ctx.db), created_by="test",
    )
    ctx.db.add(version)
    await ctx.db.flush()
    reader.deployed_version_id = version.id
    artifacts = [
        AggregateDefinition(
            model_id=reader.id, target_id=reader_target.id, physical_table_name=f"{slug}_legacy",
            status="fresh", built_for_version_id=version.id,
        ),
        AggregateDefinition(
            model_id=reader.id, target_id=reader_target.id, physical_table_name=f"{slug}_known",
            status="fresh", built_for_version_id=version.id,
            built_from_source_connection_id=connection_id, built_from_source_tables=[_q(name)],
        ),
    ]
    ctx.db.add_all(artifacts)
    await ctx.db.flush()
    return reader, version.id, reader.source_update_epoch, artifacts


@pytest.mark.parametrize("engine", [
    "postgresql", *(engine for engine in ("redshift", "sqlserver") if os.environ.get(f"ACCEPTANCE_{engine.upper()}") == "1"),
])
async def test_native_calendar_extension_refreshes_session_readers(tenant_schema_pool, engine):
    """Requires the connector acceptance source and disposable tenant metadata."""
    from shared.source_executor import ensure_target_schema, execute_source_ddl
    from shared.source_introspection import discover_columns
    from shared.tests.calendar_reader import calendar_relations, reader_config, reader_credentials

    async with _calendar_run(tenant_schema_pool) as ctx:
        db = ctx.db
        db.info["tenant_id"] = _USER.tenant_id
        connection = await db.get(ProjectConnection, ctx.connection.id)
        connection.connection_type = ctx.connection.connection_type = engine
        if engine != "postgresql":
            connection.encrypted_credentials = ctx.connection.encrypted_credentials = encrypt_json(reader_credentials(engine))
        schema = ctx.src + "_reader"
        connection.config = ctx.connection.config = {
            "write_access": True, "schema": schema, **reader_config(engine),
        }
        (await db.get(DataSource, ctx.source)).source_type = engine
        await db.commit()

        await ensure_target_schema(ctx.connection, schema, tenant_session=db)
        try:
            async with calendar_relations(ctx.connection, schema, db) as (leaf, target, other, dates):
                calendar = CalendarTable(
                    data_source_id=ctx.source, table_name=target, dialect=engine, date_column="date_key",
                    autocreated=True, calendar_type="standard",
                )
                db.add(calendar)
                await db.flush()
                db.add(ModelTable(
                    model_id=ctx.model, source_id=ctx.source, physical_name=target, alias="calendar",
                    display_name="Calendar", table_type="calendar", calendar_table_id=calendar.id,
                ))
                readers = [
                    await _published_reader(ctx, slug, ctx.connection.id, name)
                    for slug, name in (("short", leaf), ("qualified", target), ("distinct", other))
                ]
                await db.commit()

                async def columns(*args, **kwargs):
                    return await discover_columns(
                        ctx.connection, schema=target.split(".")[0], table=leaf,
                        tenant_session=db, with_primary_keys=False,
                    )

                body = calendar_api.CalendarAutoCreateRequest(
                    table_name=target, calendar_type="standard", extend_existing=True,
                    start_date=date(2025, 1, 1), end_date=date(2025, 1, 3),
                )
                with (
                    patch.object(calendar_api, "_execute_ddl", _PRODUCTION_CALENDAR_EXECUTE_DDL),
                    patch("src.api.connections._connection_introspect_via_router", columns),
                ):
                    for _ in range(2):
                        await calendar_api.auto_create_calendar(
                            ctx.project, ctx.model, ctx.source, body, current_user=_USER,
                        )
                assert await dates(leaf) == await dates(target) == ["2025-01-01", "2025-01-02", "2025-01-03"]
                assert await dates(other) == ["2025-02-01", "2025-02-02"]
                for (reader, version, epoch, artifacts), affected in zip(readers, (True, True, False)):
                    await db.refresh(reader)
                    assert reader.deployed_version_id == version
                    assert reader.source_update_epoch > epoch if affected else reader.source_update_epoch == epoch
                    for artifact in artifacts:
                        await db.refresh(artifact)
                        assert artifact.is_stale is affected
                        assert artifact.source_update_epoch == (reader.source_update_epoch if affected else None)
        finally:
            await execute_source_ddl(
                ctx.connection, "DROP SCHEMA " + quote_identifier(engine, schema), tenant_session=db,
            )


async def _check_published_calendar_storage_survives_undeployed_type_change(run, entry):
    """Published snapshot columns and results survive every destructive entry.

    Extending the calendar refreshes every published reader of its storage,
    including one whose bare name the source session resolves, and no reader
    of another table with the same name (Bug-14005, Bug-17811, Bug-17919).
    """
    async with _lifecycle(run) as ctx:
        if entry == "generate":
            # Older discovered model tables can retain their short physical names.
            connection = await ctx.db.get(ProjectConnection, ctx.connection.id)
            connection.config = ctx.connection.config = {**connection.config, "schema": ctx.src}
            short_table = ModelTable(
                model_id=ctx.model, source_id=ctx.source, physical_name="fin_cal",
                alias="legacy_calendar", display_name="Legacy calendar", table_type="calendar",
            )
            ctx.db.add(short_table)
            await ctx.db.commit()
            short_table_id = short_table.id
        await _generate_with_date_hierarchy(ctx)
        generated = await _calendar(ctx)
        calendar_id = generated.id
        fact_columns = {column.column_name: column for column in (await ctx.db.execute(
            select(ModelColumn).where(ModelColumn.model_table_id == ctx.fact_id)
        )).scalars().all()}
        date_id = fact_columns["sale_date"].id
        ctx.db.add(Dimension(model_id=ctx.model, name="Sale date", source_column_id=date_id,
            is_time_dim=True, time_grain="day"))
        base = Measure(model_id=ctx.model, name="sales", source_column_id=fact_columns["amount"].id,
            default_agg="sum", date_dimension_column_id=date_id)
        ctx.db.add(base)
        await ctx.db.flush()
        ctx.db.add(Measure(model_id=ctx.model, name="sales_prior", source_column_id=base.source_column_id,
            default_agg="sum", variant_kind="prior_year", variant_of_measure_id=base.id,
            date_dimension_column_id=date_id))
        await ctx.db.commit()
        served_before = await _existing_variant_totals(ctx, level_name="Fiscal Half", keep_deployed=True)
        snapshot = await snapshot_model(ctx.model, ctx.db)
        deployed_id = (await ctx.db.get(Model, ctx.model)).deployed_version_id
        # This is exactly the physical projection named by the deployed snapshot.
        if entry == "generate":
            pinned = next(row for row in snapshot["tables"] if row["id"] == str(short_table_id))
            assert pinned["calendar_table_id"] == str(calendar_id)
            assert pinned["physical_name"] == "fin_cal"
        query = f'SELECT date_key, half_no, year_no FROM {_q(ctx.calendar_name)} ORDER BY date_key'
        async with ctx.source_engine.connect() as source:
            before = (await source.execute(text(query))).all()
        with pytest.raises(HTTPException) as refused:
            if entry == "generate":
                await _generate(ctx, 1, "iso_week")
            elif entry == "update":
                await calendar_api.update_calendar(**_route(ctx), calendar_id=generated.id,
                    body=calendar_api.CalendarUpdateRequest(calendar_type="iso_week"), current_user=_USER)
            else:
                await _bind(ctx, calendar_type="iso_week", date_column="date_key", year_column="year_no")
        assert refused.value.status_code == 409
        assert refused.value.detail["code"] == "CALENDAR_PUBLISHED_STORAGE_IN_USE"
        await ctx.db.rollback()
        assert _snapshot_definition(await snapshot_model(ctx.model, ctx.db)) == _snapshot_definition(snapshot)
        async with ctx.source_engine.connect() as source:
            assert (await source.execute(text(query))).all() == before

        assert await _existing_variant_totals(ctx, level_name="Fiscal Half", keep_deployed=True) == served_before
        assert (await ctx.db.get(Model, ctx.model)).deployed_version_id == deployed_id

        if entry == "generate":
            other_schema = ctx.src + "_baseline"
            other_model = Model(
                project_id=ctx.project, slug="other-calendar", display_name="Other calendar",
                seed=uuid.uuid4().hex,
            )
            ctx.db.add(other_model)
            await ctx.db.flush()
            other_source = DataSource(
                model_id=other_model.id, project_connection_id=ctx.connection.id,
                source_type="postgresql", display_name="Other source", default_schema=other_schema,
            )
            other_target = DataTarget(
                model_id=other_model.id, project_connection_id=ctx.connection.id,
                target_type="postgresql", display_name="Other target",
            )
            ctx.db.add_all([other_source, other_target])
            await ctx.db.flush()
            other_calendar = CalendarTable(
                data_source_id=other_source.id, table_name=f"{other_schema}.fin_cal",
                dialect="postgresql", date_column="business_day",
            )
            ctx.db.add(other_calendar)
            await ctx.db.flush()
            ctx.db.add(ModelTable(
                model_id=other_model.id, source_id=other_source.id, physical_name=f"{other_schema}.fin_cal",
                alias="other_calendar", display_name="Other calendar", table_type="calendar",
                calendar_table_id=other_calendar.id,
            ))
            await ctx.db.flush()
            other_version = ModelVersion(
                model_id=other_model.id, version_number=1,
                snapshot_json=await snapshot_model(other_model.id, ctx.db), created_by="test",
            )
            ctx.db.add(other_version)
            await ctx.db.flush()
            other_model.deployed_version_id = other_version.id

            # The connection's search path supplies the calendar although the
            # source declares a schema that has no such table.
            session_reader = await _published_reader(
                ctx, "session-calendar", ctx.connection.id, config={"schema": ctx.src + "_declared"},
            )
            # Another connection's preferred schema holds its own fin_cal.
            preferred = ProjectConnection(
                project_id=ctx.project, display_name="Preferred schema", connection_type="postgresql",
                encrypted_credentials=ctx.connection.encrypted_credentials, config={"schema": other_schema},
            )
            ctx.db.add(preferred)
            await ctx.db.flush()
            preferred_reader = await _published_reader(ctx, "preferred-calendar", preferred.id, config={})
            legacy = AggregateDefinition(
                model_id=ctx.model, target_id=ctx.target, physical_table_name="legacy_summary", status="fresh",
                built_for_version_id=deployed_id,
            )
            short_footprint = AggregateDefinition(
                model_id=ctx.model, target_id=ctx.target, physical_table_name="short_summary", status="fresh",
                built_for_version_id=deployed_id, built_from_source_connection_id=ctx.connection.id,
                built_from_source_tables=['"fin_cal"'],
            )
            unaffected = AggregateDefinition(
                model_id=other_model.id, target_id=other_target.id, physical_table_name="other_summary",
                status="fresh", built_for_version_id=other_version.id,
            )
            ctx.db.add_all([legacy, short_footprint, unaffected])
            model = await ctx.db.get(Model, ctx.model)
            original_epoch, other_epoch = model.source_update_epoch, other_model.source_update_epoch
            # Imported calendars have their source rows but may lack local history.
            await ctx.db.execute(delete(CalendarHistoryProvenance).where(
                CalendarHistoryProvenance.calendar_id == calendar_id,
            ))
            await ctx.db.commit()
            body = calendar_api.CalendarAutoCreateRequest(
                table_name=ctx.calendar_name, calendar_type="fiscal", fiscal_year_start_month=4,
                start_date=date(2025, 12, 31), end_date=date(2026, 1, 3), extend_existing=True,
            )
            for _ in range(2):
                response = await calendar_api.auto_create_calendar(
                    ctx.project, ctx.model, ctx.source, body, current_user=_USER,
                )
                assert response.id == calendar_id
            one_day = calendar_api.CalendarAutoCreateRequest(
                table_name=ctx.calendar_name, calendar_type="fiscal", fiscal_year_start_month=4,
                start_date=date(2026, 1, 4), end_date=date(2026, 1, 4), extend_existing=True,
            )
            await calendar_api.auto_create_calendar(
                ctx.project, ctx.model, ctx.source, one_day, current_user=_USER,
            )
            async with ctx.source_engine.connect() as source:
                extended = (await source.execute(text(query))).all()
            assert extended == before + [(date(2026, 1, day), 2, 2025) for day in range(1, 5)]
            await ctx.db.refresh(model)
            assert model.deployed_version_id == deployed_id
            assert model.source_update_epoch > original_epoch
            for artifact in (legacy, short_footprint):
                await ctx.db.refresh(artifact)
                assert artifact.source_update_epoch == model.source_update_epoch
                assert artifact.is_stale is True
            await ctx.db.refresh(other_model)
            await ctx.db.refresh(unaffected)
            assert other_model.source_update_epoch == other_epoch
            assert unaffected.source_update_epoch is None
            assert unaffected.is_stale is False
            reader, version_id, epoch, artifacts = session_reader
            await ctx.db.refresh(reader)
            assert reader.deployed_version_id == version_id
            assert reader.source_update_epoch > epoch
            for artifact in artifacts:
                await ctx.db.refresh(artifact)
                assert artifact.source_update_epoch == reader.source_update_epoch
                assert artifact.is_stale is True
            reader, version_id, epoch, artifacts = preferred_reader
            await ctx.db.refresh(reader)
            assert (reader.deployed_version_id, reader.source_update_epoch) == (version_id, epoch)
            for artifact in artifacts:
                await ctx.db.refresh(artifact)
                assert (artifact.source_update_epoch, artifact.is_stale) == (None, False)
            assert await _existing_variant_totals(ctx, level_name="Fiscal Half", keep_deployed=True) == served_before


async def _check_manual_retail_bind_preserves_the_declared_pattern(run):
    async with _lifecycle(run) as ctx:
        mappings = dict(
            calendar_type="retail_445", fiscal_year_start_month=1,
            date_column="date_key", year_column="retail_year", month_column="retail_period",
        )
        for pattern, expected_period in (("5-4-4", 1), ("4-4-5", 2)):
            script = await calendar_api.emit_calendar_script(
                ctx.project, ctx.model, ctx.source, current_user=_USER,
                body=calendar_api.CalendarScriptRequest(
                    table_name=ctx.calendar_name, start_date=date(2024, 2, 4), end_date=date(2024, 3, 3),
                    calendar_type="retail_445", retail_week_pattern=pattern,
                ),
            )
            async with ctx.source_engine.begin() as conn:
                raw = await conn.get_raw_connection()
                await raw.driver_connection.execute(script.ddl)
            bound = await _bind(ctx, **mappings, retail_week_pattern=pattern)
            assert bound.retail_week_pattern == pattern
            assert bound.autocreated is False
            rebound = await _bind(ctx, **mappings)
            assert rebound.id == bound.id
            assert (await _calendar(ctx)).retail_week_pattern == pattern
            rows = await _source_rows(ctx, f"SELECT date_key, retail_period FROM {_q(ctx.calendar_name)}")
            assert rows[date(2024, 3, 3)] == expected_period


async def _check_generated_retail_rebind_refuses_a_conflicting_pattern(run, pattern):
    async with _lifecycle(run) as ctx:
        generated = await calendar_api.auto_create_calendar(
            ctx.project, ctx.model, ctx.source, current_user=_USER,
            body=calendar_api.CalendarAutoCreateRequest(
                table_name=ctx.calendar_name, start_date=date(2024, 2, 4), end_date=date(2024, 3, 3),
                calendar_type="retail_445", retail_week_pattern=pattern, confirm_rebuild=True,
            ),
        )
        mappings = {name: getattr(generated, name) for name in calendar_api._CALENDAR_COLUMN_FIELDS}
        mappings.update(
            calendar_type="retail_445", fiscal_year_start_month=1, year_caption_column="year_label",
        )
        rebound = await _bind(ctx, **mappings, retail_week_pattern=pattern or "4-5-4")
        assert rebound.id == generated.id
        assert rebound.retail_week_pattern == pattern
        before = _snapshot_definition(await snapshot_model(ctx.model, ctx.db))
        query = f"SELECT date_key, retail_period FROM {_q(ctx.calendar_name)}"
        periods = await _source_rows(ctx, query)
        assert periods[date(2024, 3, 3)] == (1 if pattern == "5-4-4" else 2)
        with pytest.raises(HTTPException, match="Use Generate new") as refused:
            await _bind(ctx, **mappings, retail_week_pattern="4-4-5", confirm_rebuild=True)
        assert refused.value.status_code == 409
        await ctx.db.rollback()
        assert _snapshot_definition(await snapshot_model(ctx.model, ctx.db)) == before
        assert await _source_rows(ctx, query) == periods


async def _check_type_pruning_preserves_authored_attributes_on_generated_level(run, role):
    """F3: a generated half-year key cannot own the modeller's later attributes."""
    async with _lifecycle(run) as ctx:
        await _generate_with_date_hierarchy(ctx)
        hierarchy = await _hierarchy(ctx)
        half = (await ctx.db.execute(select(HierarchyLevel).where(
            HierarchyLevel.hierarchy_id == hierarchy.id, HierarchyLevel.time_unit == "half",
        ))).scalar_one()
        attr = HierarchyLevelAttribute(level_id=half.id, attribute_id=half.key_attribute_id,
            attribute_source="physical_column", role=role)
        ctx.db.add(attr)
        await ctx.db.commit()
        before = await snapshot_model(ctx.model, ctx.db)
        with pytest.raises(HTTPException, match="level attributes"):
            await _generate(ctx, 1, "iso_week")
        await ctx.db.rollback()
        assert _snapshot_definition(await snapshot_model(ctx.model, ctx.db)) == _snapshot_definition(before)


async def _check_calendar_remap_preserves_canonical_visibility_and_physical_type(run):
    """F4: a newly exposed alias period must retain the canonical hidden flag."""
    async with _lifecycle(run) as ctx:
        generated = await _generate(ctx, 4)
        canonical = (await ctx.db.execute(select(ModelTable).where(
            ModelTable.calendar_table_id == generated.id,
        ))).scalar_one()
        columns = (await ctx.db.execute(select(ModelColumn).where(
            ModelColumn.model_table_id == canonical.id,
        ))).scalars().all()
        week = next(column for column in columns if column.column_name == "week_no")
        week.is_hidden, week.hidden_reason, week.data_type = True, "manual", "bigint"
        alias = ModelTable(model_id=ctx.model, source_id=ctx.source, physical_name=ctx.calendar_name,
            table_type="calendar", alias="other_calendar", display_name="Other calendar", calendar_table_id=generated.id,
            alias_of_table_id=canonical.id)
        ctx.db.add(alias)
        await ctx.db.flush()
        ctx.db.add_all(ModelColumn(model_table_id=alias.id, column_name=column.column_name,
            data_type=column.data_type, is_nullable=column.is_nullable)
            for column in columns if column.column_name != "week_no")
        await ctx.db.commit()
        async with ctx.source_engine.begin() as source:
            await source.execute(text(f'ALTER TABLE {_q(ctx.calendar_name)} ALTER COLUMN week_no TYPE bigint'))
        await calendar_api.update_calendar(**_route(ctx), calendar_id=generated.id,
            body=calendar_api.CalendarUpdateRequest(month_column="week_no"), current_user=_USER)
        mapped = (await ctx.db.execute(select(ModelColumn).where(
            ModelColumn.model_table_id == alias.id, ModelColumn.column_name == "week_no",
        ))).scalar_one()
        assert mapped.is_hidden and mapped.hidden_reason == "manual"
        assert mapped.data_type == "bigint"
        async with ctx.source_engine.connect() as source:
            assert (await source.execute(text(
                f'SELECT week_no FROM {_q(ctx.calendar_name)} WHERE date_key = \'2024-01-08\''
            ))).scalar_one() == 2


async def _check_calendar_period_mapping_rejects_non_integer_source_columns(run, column_type, entry):
    """F4: a physical column's existence does not prove a usable period mapping."""
    async with _lifecycle(run) as ctx:
        generated = await _generate(ctx, 4)
        async with ctx.source_engine.begin() as source:
            await source.execute(text(f'ALTER TABLE {_q(ctx.calendar_name)} ADD COLUMN bad_period {column_type}'))
        before = await snapshot_model(ctx.model, ctx.db)
        with pytest.raises(HTTPException, match="source type") as refused:
            if entry == "update":
                await calendar_api.update_calendar(**_route(ctx), calendar_id=generated.id,
                    body=calendar_api.CalendarUpdateRequest(month_column="bad_period"), current_user=_USER)
            else:
                await _bind(ctx, date_column="date_key", year_column="year_no", month_column="bad_period")
        assert refused.value.status_code == 400
        await ctx.db.rollback()
        assert _snapshot_definition(await snapshot_model(ctx.model, ctx.db)) == _snapshot_definition(before)


async def _check_calendar_source_transaction_rolls_back_failure_after_drop(run):
    """A failed replacement fill preserves the original source rows and metadata."""
    async with _lifecycle(run) as ctx:
        await _generate(ctx, 4)
        before_definition = _snapshot_definition(await snapshot_model(ctx.model, ctx.db))
        async with ctx.source_engine.connect() as source:
            before = (await source.execute(text(f'SELECT * FROM {_q(ctx.calendar_name)} ORDER BY date_key'))).all()

        async def fail_after_replacing(connection, ddl, db, **kwargs):
            await _PRODUCTION_CALENDAR_EXECUTE_DDL(
                connection, ddl + "SELECT injected_invalid_calendar_ddl;", db, **kwargs,
            )

        with patch.object(calendar_api, "_execute_ddl", new=fail_after_replacing):
            with pytest.raises(HTTPException) as failure:
                await _generate(ctx, 1, "iso_week")
        assert failure.value.status_code == 502
        assert _snapshot_definition(await snapshot_model(ctx.model, ctx.db)) == before_definition
        async with ctx.source_engine.connect() as source:
            assert (await source.execute(text(f'SELECT * FROM {_q(ctx.calendar_name)} ORDER BY date_key'))).all() == before


async def _check_generate_protects_migrated_direct_alias_consumers(run, consumer):
    """Bug-12389 / F1: migration-linked alias columns cascade even without a calendar marker."""
    async with _lifecycle(run) as ctx:
        await _bind(ctx, date_column="business_day", year_column="fy_apr")
        canonical = (await ctx.db.execute(select(ModelColumn).join(ModelTable).where(
            ModelTable.calendar_table_id == (await _calendar(ctx)).id,
            ModelColumn.column_name == "fy_apr",
        ))).scalar_one()
        alias = ModelTable(model_id=ctx.model, source_id=ctx.source, physical_name=ctx.calendar_name,
            table_type="calendar", alias="legacy_alias", display_name="Legacy alias",
            alias_of_table_id=canonical.model_table_id, calendar_table_id=None)
        ctx.db.add(alias)
        await ctx.db.flush()
        async with ctx.source_engine.begin() as source:
            await source.execute(text(f'ALTER TABLE {_q(ctx.calendar_name)} ADD COLUMN date_key date'))
            await source.execute(text(f'UPDATE {_q(ctx.calendar_name)} SET date_key = business_day'))
        ctx.db.add(ModelColumn(model_table_id=canonical.model_table_id, column_name="date_key", data_type="date"))
        await ctx.db.flush()
        copies = {column.column_name: ModelColumn(model_table_id=alias.id,
            column_name=column.column_name, data_type=column.data_type) for column in (
                await ctx.db.execute(select(ModelColumn).where(
                    ModelColumn.model_table_id == canonical.model_table_id))
            ).scalars().all()}
        ctx.db.add_all(copies.values())
        await ctx.db.flush()
        copied = copies["fy_apr"]
        # Exercise the current persisted alias link directly; historical
        # backfill replay is not part of calendar runtime acceptance.
        copied.alias_of_column_id = canonical.id
        await ctx.db.flush()
        assert (await ctx.db.execute(text(
            "SELECT alias_of_column_id FROM model_columns WHERE id = :id"
        ), {"id": copied.id})).scalar_one() == canonical.id
        if consumer == "dimension":
            ctx.db.add(Dimension(model_id=ctx.model, name="Authored alias year", source_column_id=copied.id))
        else:
            hierarchy = HierarchyDefinition(model_id=ctx.model, name="Authored alias year", type="explicit")
            ctx.db.add(hierarchy)
            await ctx.db.flush()
            level = HierarchyLevel(hierarchy_id=hierarchy.id, name="Year", ordinal=0,
                key_attribute_source="physical_column",
                key_attribute_id=copied.id if consumer == "hierarchy_key" else copies["date_key"].id)
            ctx.db.add(level)
            await ctx.db.flush()
            if consumer == "hierarchy_attribute":
                ctx.db.add(HierarchyLevelAttribute(level_id=level.id, attribute_id=copied.id,
                    attribute_source="physical_column", role="display"))
        await ctx.db.commit()
        before = _snapshot_definition(await snapshot_model(ctx.model, ctx.db))
        source_before = await _source_totals(ctx)
        with pytest.raises(HTTPException) as refused:
            await _generate(ctx, 4, confirm_rebuild=True)
        assert refused.value.status_code == 409
        assert "Authored alias year" in refused.value.detail
        await ctx.db.rollback()
        assert _snapshot_definition(await snapshot_model(ctx.model, ctx.db)) == before
        assert await _source_totals(ctx) == source_before


async def _check_clearing_a_used_period_mapping_preserves_queries_and_health(run, entry, slot, provenance):
    """Bug-12390 / F2: non-NULL to NULL cannot strand a generated level on an obsolete mapping."""
    async with _lifecycle(run) as ctx:
        await _generate_with_date_hierarchy(ctx)
        if provenance == "legacy":
            hierarchy = await _hierarchy(ctx)
            hierarchy.date_config = {key: value for key, value in hierarchy.date_config.items()
                if key not in {"generated_level_keys", "generated_dimension_ids"}}
            await ctx.db.commit()
        before = _snapshot_definition(await snapshot_model(ctx.model, ctx.db))
        health_before = await _check_hierarchy_health(ctx.db, await _hierarchy(ctx))
        await _assert_totals_agree(ctx, "before removal")
        cal = await _calendar(ctx)
        calendar_id = cal.id
        mappings = {field: getattr(cal, field) for field in calendar_api._CALENDAR_COLUMN_FIELDS}
        with pytest.raises(HTTPException) as refused:
            if entry == "update":
                await calendar_api.update_calendar(**_route(ctx), calendar_id=calendar_id,
                    body=calendar_api.CalendarUpdateRequest(**{slot: None}), current_user=_USER)
            else:
                await _bind(ctx, **{**mappings, slot: None}, year_caption_column="year_label")
        assert refused.value.status_code == 409
        assert slot in refused.value.detail
        await ctx.db.rollback()
        assert _snapshot_definition(await snapshot_model(ctx.model, ctx.db)) == before
        assert await _check_hierarchy_health(ctx.db, await _hierarchy(ctx)) == health_before
        await _assert_totals_agree(ctx, "after refused removal")


async def _check_existing_caption_reconciles_source_metadata_and_restrictive_visibility(run, entry, hidden_owner):
    """Bug-12391 / F3: an advertised caption follows verified source metadata without unhiding it."""
    async with _lifecycle(run) as ctx:
        generated = await _generate(ctx, 4)
        canonical = (await ctx.db.execute(select(ModelColumn).join(ModelTable).where(
            ModelTable.calendar_table_id == generated.id, ModelColumn.column_name == "year_label",
        ))).scalar_one()
        alias = ModelTable(model_id=ctx.model, source_id=ctx.source, physical_name=ctx.calendar_name,
            table_type="calendar", alias="caption_alias", display_name="Caption alias",
            alias_of_table_id=canonical.model_table_id, calendar_table_id=generated.id)
        ctx.db.add(alias)
        await ctx.db.flush()
        caption = ModelColumn(model_table_id=alias.id, column_name="year_label", data_type="string",
            is_nullable=True)
        ctx.db.add(caption)
        hidden = canonical if hidden_owner == "canonical" else caption
        hidden.is_hidden, hidden.hidden_reason = True, "manual"
        await ctx.db.commit()
        caption_id = caption.id
        async with ctx.source_engine.begin() as source:
            await source.execute(text(f'ALTER TABLE {_q(ctx.calendar_name)} ALTER COLUMN year_label TYPE varchar(40)'))
            await source.execute(text(f'ALTER TABLE {_q(ctx.calendar_name)} ALTER COLUMN year_label SET NOT NULL'))
        if entry == "update":
            await calendar_api.update_calendar(**_route(ctx), calendar_id=generated.id,
                body=calendar_api.CalendarUpdateRequest(year_caption_column="year_label"), current_user=_USER)
        else:
            await _bind(ctx, date_column="date_key", year_column="year_no", year_caption_column="year_label")
        ctx.db.expire_all()
        caption = await ctx.db.get(ModelColumn, caption_id)
        assert caption.data_type == "character varying"
        assert caption.is_nullable is False
        assert caption.is_hidden is True and caption.hidden_reason == "manual"


async def _check_calendar_undo_preserves_a_later_definition_edit(run, entry, edit):
    """Bug-12392 / F4: a current history token cannot overwrite a later Update or Bind."""
    async with _lifecycle(run) as ctx:
        await _generate(ctx, 4)
        generated = await _generate(ctx, 4)
        changes = {"year_caption_column": None} if edit == "caption" else {"month_column": "week_no"}
        if entry == "update":
            await calendar_api.update_calendar(**_route(ctx), calendar_id=generated.id,
                body=calendar_api.CalendarUpdateRequest(**changes), current_user=_USER)
        else:
            cal = await _calendar(ctx)
            mappings = {field: getattr(cal, field) for field in calendar_api._CALENDAR_COLUMN_FIELDS}
            await _bind(ctx, **{**mappings, "year_caption_column": "year_label", **changes})
        before = _snapshot_definition(await snapshot_model(ctx.model, ctx.db))
        rows = await _calendar_rows(ctx, include_label=True)
        with pytest.raises(HTTPException) as refused:
            await calendar_api.undo_auto_created_calendar(
                project_id=ctx.project, model_id=ctx.model, source_id=ctx.source, calendar_id=generated.id,
                body=calendar_api.CalendarUndoRequest(history_provenance=generated.history_provenance["token"]),
                current_user=_USER)
        assert refused.value.status_code == 409
        assert "later calendar edit" in refused.value.detail
        await ctx.db.rollback()
        assert _snapshot_definition(await snapshot_model(ctx.model, ctx.db)) == before
        assert await _calendar_rows(ctx, include_label=True) == rows


async def _check_clearing_an_unused_period_mapping_keeps_generated_levels(run, entry):
    """Bug-12390: a mapping with no generated level can still be cleared."""
    async with _lifecycle(run) as ctx:
        await _generate_with_date_hierarchy(ctx)
        cal = await _calendar(ctx)
        calendar_id = cal.id
        assert not (await ctx.db.execute(select(HierarchyLevel).where(
            HierarchyLevel.time_unit == "week"))).scalars().all()
        health = await _check_hierarchy_health(ctx.db, await _hierarchy(ctx))
        if entry == "update":
            await calendar_api.update_calendar(**_route(ctx), calendar_id=calendar_id,
                body=calendar_api.CalendarUpdateRequest(week_column=None), current_user=_USER)
        else:
            mappings = {field: getattr(cal, field) for field in calendar_api._CALENDAR_COLUMN_FIELDS}
            await _bind(ctx, **{**mappings, "week_column": None}, year_caption_column="year_label")
        assert (await _calendar(ctx)).week_column is None
        assert await _check_hierarchy_health(ctx.db, await _hierarchy(ctx)) == health
        await _assert_totals_agree(ctx, "unused mapping cleared")


async def _check_calendar_undo_requires_a_complete_definition_after_image(run):
    """Bug-12392: older history cannot prove that restoring a definition is safe."""
    async with _lifecycle(run) as ctx:
        await _generate(ctx, 4)
        generated = await _generate(ctx, 4)
        provenance = (await ctx.db.execute(select(CalendarHistoryProvenance).where(
            CalendarHistoryProvenance.token == uuid.UUID(generated.history_provenance["token"])
        ))).scalar_one()
        provenance.generated_metadata = {key: value for key, value in provenance.generated_metadata.items()
            if key != "calendar_after"}
        await ctx.db.commit()
        before = _snapshot_definition(await snapshot_model(ctx.model, ctx.db))
        with pytest.raises(HTTPException) as refused:
            await calendar_api.undo_auto_created_calendar(
                project_id=ctx.project, model_id=ctx.model, source_id=ctx.source, calendar_id=generated.id,
                body=calendar_api.CalendarUndoRequest(history_provenance=generated.history_provenance["token"]),
                current_user=_USER)
        assert refused.value.status_code == 409
        assert "complete calendar definition" in refused.value.detail
        await ctx.db.rollback()
        assert _snapshot_definition(await snapshot_model(ctx.model, ctx.db)) == before


async def _check_caption_metadata_reconciliation_remains_reversible(run):
    """Bug-12391: repeated reconciliation records only actual metadata changes for Undo."""
    async with _lifecycle(run) as ctx:
        first = await _generate(ctx, 4)
        caption = (await ctx.db.execute(select(ModelColumn).join(ModelTable).where(
            ModelTable.calendar_table_id == first.id, ModelColumn.column_name == "year_label"
        ))).scalar_one()
        caption.data_type = "text"
        await ctx.db.commit()
        before = _snapshot_definition(await snapshot_model(ctx.model, ctx.db))
        generated = await _generate(ctx, 4)
        await calendar_api.undo_auto_created_calendar(
            project_id=ctx.project, model_id=ctx.model, source_id=ctx.source, calendar_id=generated.id,
            body=calendar_api.CalendarUndoRequest(history_provenance=generated.history_provenance["token"]),
            current_user=_USER)
        ctx.db.expire_all()
        assert _snapshot_definition(await snapshot_model(ctx.model, ctx.db)) == before


async def _check_bug12430_new_calendar_undo_preserves_later_mapping_edits(run, entry):
    """Generate -> Update/Bind -> Undo refuses before changing tenant metadata."""
    async with _lifecycle(run) as ctx:
        generated = await _generate(ctx, 4)
        cal = await _calendar(ctx)
        if entry == "update":
            await calendar_api.update_calendar(**_route(ctx), calendar_id=cal.id,
                body=calendar_api.CalendarUpdateRequest(week_column=None), current_user=_USER)
        else:
            mappings = {field: getattr(cal, field) for field in calendar_api._CALENDAR_COLUMN_FIELDS}
            await _bind(ctx, **{**mappings, "week_column": None}, year_caption_column="year_label")
        before = _snapshot_definition(await snapshot_model(ctx.model, ctx.db))
        source_before = await _calendar_rows(ctx, include_label=True)
        with pytest.raises(HTTPException) as refused:
            await calendar_api.undo_auto_created_calendar(
                project_id=ctx.project, model_id=ctx.model, source_id=ctx.source, calendar_id=generated.id,
                body=calendar_api.CalendarUndoRequest(history_provenance=generated.history_provenance["token"]),
                current_user=_USER)
        assert refused.value.status_code == 409
        assert "later calendar edit" in refused.value.detail
        assert _snapshot_definition(await snapshot_model(ctx.model, ctx.db)) == before
        assert (await _calendar(ctx)).week_column is None
        assert await _calendar_rows(ctx, include_label=True) == source_before
        provenance = (await ctx.db.execute(select(CalendarHistoryProvenance).where(
            CalendarHistoryProvenance.token == uuid.UUID(generated.history_provenance["token"])
        ))).scalar_one()
        assert provenance.calendar_id == generated.id


async def _check_bug12432_calendar_undo_preserves_later_table_names(run, reused, field):
    """A name-only Bind must not be reversed or deleted by an earlier Generate."""
    async with _lifecycle(run) as ctx:
        generated = await _generate(ctx, 4)
        if reused:
            generated = await _generate(ctx, 4)
        cal = await _calendar(ctx)
        mappings = {name: getattr(cal, name) for name in calendar_api._CALENDAR_COLUMN_FIELDS}
        await _bind(ctx, **mappings, year_caption_column="year_label", **{field: "renamed_calendar"})
        provenance = (await ctx.db.execute(select(CalendarHistoryProvenance).where(
            CalendarHistoryProvenance.token == uuid.UUID(generated.history_provenance["token"])
        ))).scalar_one()
        assert provenance.generated_metadata["calendar_after"] == {
            name: getattr(cal, name) for name in calendar_api._CALENDAR_DEFINITION_FIELDS
        }
        before = _snapshot_definition(await snapshot_model(ctx.model, ctx.db))
        source_before = await _calendar_rows(ctx, include_label=True)
        with pytest.raises(HTTPException) as refused:
            await calendar_api.undo_auto_created_calendar(
                project_id=ctx.project, model_id=ctx.model, source_id=ctx.source, calendar_id=generated.id,
                body=calendar_api.CalendarUndoRequest(history_provenance=generated.history_provenance["token"]),
                current_user=_USER)
        assert refused.value.status_code == 409
        assert "later calendar table edit" in refused.value.detail
        assert _snapshot_definition(await snapshot_model(ctx.model, ctx.db)) == before
        assert provenance.calendar_id == generated.id
        assert await _calendar_rows(ctx, include_label=True) == source_before


async def _check_bug12431_alias_column_removal_cascades_after_create_and_restore(run, mode):
    """Canonical column deletion removes its occurrence after authoring or restore."""
    from sqlalchemy import delete
    from shared.db.models import FactGroup, FactGroupTableBinding
    from shared.model_snapshot.rehydrator import rehydrate_into_live, RehydrationMode
    from shared.schemas.pydantic_models import ModelTableCreate
    from src.api import tables as tables_api

    async with _lifecycle(run) as ctx:
        group = FactGroup(model_id=ctx.model, name="Facts", slug="facts")
        ctx.db.add(group)
        await ctx.db.flush()
        ctx.db.add(FactGroupTableBinding(fact_group_id=group.id, model_table_id=ctx.fact_id))
        await ctx.db.commit()

        async def _tenant_db(_tenant_id):
            yield ctx.db

        with patch.object(tables_api, "get_tenant_db", new=_tenant_db):
            alias = await tables_api.create_table(ctx.project, ctx.model, ctx.source,
                ModelTableCreate(table_type="fact", alias_of_table_id=ctx.fact_id,
                    physical_name=f"{ctx.src}.sales", alias="sales_alias", display_name="Sales alias"),
                current_user=_USER)
        canonical_id = (await ctx.db.execute(select(ModelColumn.id).where(
            ModelColumn.model_table_id == ctx.fact_id, ModelColumn.column_name == "amount"
        ))).scalar_one()
        alias_id = (await ctx.db.execute(select(ModelColumn.id).where(
            ModelColumn.model_table_id == alias.id, ModelColumn.column_name == "amount"
        ))).scalar_one()
        if mode != "created":
            snap = await snapshot_model(ctx.model, ctx.db)
            # Alias-first input must still restore the self-FK successfully.
            snap["columns"].sort(key=lambda column: column["model_table_id"] != str(alias.id))
            if mode == "legacy":
                # The branch-v16 format predates column identities; v17 and
                # later must persist them.
                snap["schema_version"] = 16
                for column in snap["columns"]:
                    column.pop("alias_of_column_id", None)
            await rehydrate_into_live(ctx.model, snap, ctx.db, mode=RehydrationMode.RESTORE)
            await ctx.db.commit()
        await ctx.db.execute(delete(ModelColumn).where(ModelColumn.id == canonical_id))
        await ctx.db.commit()
        ctx.db.expire_all()
        assert await ctx.db.get(ModelColumn, canonical_id) is None
        assert await ctx.db.get(ModelColumn, alias_id) is None
        remaining = (await ctx.db.execute(select(ModelColumn.column_name).where(
            ModelColumn.model_table_id == alias.id
        ))).scalars().all()
        assert remaining == ["sale_date"]


_CALENDAR_TYPES = ("fiscal", "standard", "iso_week", "retail_445", "hijri", "thai_buddhist")


@pytest.mark.usefixtures("deploy_bytecode_cache")
@pytest.mark.parametrize("calendar_type", _CALENDAR_TYPES)
@pytest.mark.usefixtures("deploy_bytecode_cache")
async def test_calendar_lifecycle_by_type(tenant_schema_pool, calendar_type):
    """Run every calendar check with one fixture per type and real transactions."""
    checks = [
        (_check_generate_cannot_bypass_bound_table_confirmation_with_full_source_qualification, 'fiscal', [{}]),
        (_check_legacy_short_registration_preserves_consent_and_reuses_identity, 'fiscal', [{'entry': 'generate'}, {'entry': 'bind'}, {'entry': 'dependency_guard'}]),
        (_check_short_registration_does_not_match_another_schema, 'fiscal', [{}]),
        (_check_delayed_regeneration_publishes_metadata_only_after_the_rebuild, 'fiscal', [
            {'entry': entry, 'later_change': later_change}
            for entry in ('update', 'bind')
            for later_change in ('caption_only', 'mapping_only')
        ]),
        (_check_history_round_trip_uses_source_scoped_table_identity, 'fiscal', [{'stored_name': 'short', 'requested_name': 'short'}, {'stored_name': 'short', 'requested_name': 'qualified'}, {'stored_name': 'qualified', 'requested_name': 'short'}, {'stored_name': 'qualified', 'requested_name': 'qualified'}]),
        (_check_history_provenance_rejects_a_different_physical_identity, 'fiscal', [{'mismatch': 'schema'}, {'mismatch': 'source'}]),
        (_check_regeneration_reads_its_own_source_through_the_batch_api, 'fiscal', [{'first_source_has_calendar': True}, {'first_source_has_calendar': False}]),
        (_check_bound_calendar_rebuild_requires_explicit_confirmation_before_any_change, 'fiscal', [{'entry': 'generate'}, {'entry': 'update_type'}, {'entry': 'update_month'}, {'entry': 'bind_type'}, {'entry': 'bind_month'}]),
        (_check_partial_type_update_to_standard_regenerates_gregorian_periods, 'standard', [{'extra_fields': {}}, {'extra_fields': {'fiscal_year_start_month': 7}}]),
        (_check_shared_date_and_day_roles_keep_separate_reference_ids, 'fiscal', [{'entry': 'day_edit'}, {'entry': 'generate'}]),
        (_check_fiscal_calendar_lifecycle_keeps_accelerated_totals_equal_to_source, 'fiscal', [{}]),
        (_check_type_change_on_a_bound_calendar_triggers_generate, 'standard', [{}]),
        (_check_generate_refuses_to_drop_a_column_a_modeller_uses, 'fiscal', [{}]),
        (_check_calendar_month_remap_withdraws_encoding_and_history_restores_the_pair, 'standard', [{'entry': 'update'}, {'entry': 'bind'}, {'entry': 'generate'}]),
        (_check_date_mapping_remap_keeps_an_existing_time_variant_executable, 'fiscal', [{'period_date_source': 'calendar'}, {'period_date_source': 'fact'}, {'period_date_source': 'uda'}]),
        (_check_repeated_generate_preserves_authored_levels_and_their_attributes, 'retail_445', [{'key_source': 'fact'}, {'key_source': 'uda'}, {'key_source': 'calendar'}]),
        (_check_calendar_level_insertion_and_movement_preserve_unique_positions, 'fiscal', [{'ordinal': 0}, {'ordinal': 2}, {'ordinal': 5}]),
        (_check_generate_refuses_removed_keys_without_current_generated_ownership, 'fiscal', [{'ownership': 'authored'}, {'ownership': 'missing'}, {'ownership': 'changed'}]),
        (_check_type_change_removes_unavailable_generated_levels_and_names_them, 'fiscal', [{'calendar_type': 'retail_445', 'removed': {'Day', 'Fiscal Half'}, 'entry': 'generate'}, {'calendar_type': 'retail_445', 'removed': {'Day', 'Fiscal Half'}, 'entry': 'edit'}, {'calendar_type': 'iso_week', 'removed': {'Fiscal Half', 'Fiscal Quarter', 'Fiscal Period'}, 'entry': 'generate'}, {'calendar_type': 'iso_week', 'removed': {'Fiscal Half', 'Fiscal Quarter', 'Fiscal Period'}, 'entry': 'edit'}, {'calendar_type': 'hijri', 'removed': {'Fiscal Quarter', 'Fiscal Half'}, 'entry': 'generate'}, {'calendar_type': 'hijri', 'removed': {'Fiscal Quarter', 'Fiscal Half'}, 'entry': 'edit'}]),
        (_check_pruning_keeps_authored_time_dimensions_on_a_removed_key, 'fiscal', [{'provenance': 'hierarchy'}, {'provenance': 'history'}, {'provenance': 'unknown'}]),
        (_check_generate_refuses_references_to_a_caption_the_new_type_does_not_emit, 'fiscal', [{'calendar_type': 'iso_week', 'reference': 'dimension'}, {'calendar_type': 'iso_week', 'reference': 'display'}, {'calendar_type': 'hijri', 'reference': 'dimension'}, {'calendar_type': 'hijri', 'reference': 'display'}, {'calendar_type': 'thai_buddhist', 'reference': 'dimension'}, {'calendar_type': 'thai_buddhist', 'reference': 'display'}]),
        (_check_generate_does_not_retarget_an_authored_time_dimension, 'fiscal', [{}]),
        (_check_history_undo_refuses_incompatible_source_period_state, 'fiscal', [{'new_type': 'fiscal'}, {'new_type': 'standard'}]),
        (_check_caption_history_undo_refuses_an_incomplete_inverse_atomically, 'fiscal', [{'reason': 'older_history'}, {'reason': 'later_caption'}]),
        (_check_history_undo_refuses_irreversible_level_pruning, 'fiscal', [{'calendar_type': 'retail_445', 'legacy': False}, {'calendar_type': 'retail_445', 'legacy': True}, {'calendar_type': 'iso_week', 'legacy': False}, {'calendar_type': 'iso_week', 'legacy': True}, {'calendar_type': 'hijri', 'legacy': False}, {'calendar_type': 'hijri', 'legacy': True}]),
        (_check_generate_reconciles_every_alias_with_its_real_physical_schema, 'fiscal', [{'calendar_type': 'standard', 'previous_type': 'fiscal'}, {'calendar_type': 'standard', 'previous_type': 'iso_week'}, {'calendar_type': 'fiscal', 'previous_type': 'fiscal'}, {'calendar_type': 'fiscal', 'previous_type': 'iso_week'}, {'calendar_type': 'iso_week', 'previous_type': 'fiscal'}, {'calendar_type': 'iso_week', 'previous_type': 'iso_week'}, {'calendar_type': 'retail_445', 'previous_type': 'fiscal'}, {'calendar_type': 'retail_445', 'previous_type': 'iso_week'}, {'calendar_type': 'hijri', 'previous_type': 'fiscal'}, {'calendar_type': 'hijri', 'previous_type': 'iso_week'}, {'calendar_type': 'thai_buddhist', 'previous_type': 'fiscal'}, {'calendar_type': 'thai_buddhist', 'previous_type': 'iso_week'}]),
        (_check_generate_refuses_a_measure_using_an_obsolete_calendar_column, 'fiscal', [{'reference': 'source_column_id'}, {'reference': 'semi_additive_account_column_id'}]),
        (_check_failed_source_rebuild_rolls_back_column_pruning, 'fiscal', [{}]),
        (_check_history_undo_refuses_irreversible_column_pruning_without_hierarchies, 'fiscal', [{}]),
        (_check_type_change_keeps_the_delete_guard_for_an_authored_hierarchy, 'fiscal', [{}]),
        (_check_generate_refuses_a_join_on_a_dropped_calendar_column, 'fiscal', [{'calendar_side': 'left', 'generated_hierarchy': False}, {'calendar_side': 'left', 'generated_hierarchy': True}, {'calendar_side': 'right', 'generated_hierarchy': False}, {'calendar_side': 'right', 'generated_hierarchy': True}]),
        (_check_unflagged_calendar_grain_stops_serving_old_period_totals, 'fiscal', [{}]),
        (_check_calendar_dependencies_include_uda_and_hierarchy_grains_only_on_that_calendar, 'fiscal', [{}]),
        (_check_removed_generated_level_grain_is_invalidated_before_pruning, 'fiscal', [{}]),
        (_check_expression_batch_hierarchy_tracks_the_selected_calendar_and_warns_on_change, 'fiscal', [{'calendar_type': 'standard'}, {'calendar_type': 'iso_week'}, {'calendar_type': 'thai_buddhist'}]),
        (_check_generate_undo_refuses_rebuilt_source_rows_without_prior_provenance, 'standard', [{}]),
        (_check_generate_undo_refuses_later_dependency_on_created_period_column, 'standard', [{}]),
        (_check_per17_001_undo_refuses_incompatible_physical_period_state, 'fiscal', [{'scenario': 'fiscal_start'}, {'scenario': 'range_only'}]),
        (_check_per17_004_undo_refuses_authored_display_column_dependency_atomically, 'fiscal', [{}]),
        (_check_per17_005_batch_alias_preserves_hidden_calendar_column_metadata, 'fiscal', [{}]),
        (_check_new_calendar_undo_uses_owned_metadata_and_leaves_source_rows, 'fiscal', [{}]),
        (_check_existing_calendar_undo_uses_owned_metadata_when_physical_state_matches, 'fiscal', [{}]),
        (_check_new_calendar_undo_refuses_later_authored_alias_or_join_atomically, 'fiscal', [{'later_dependency': 'alias'}, {'later_dependency': 'join'}]),
        (_check_legacy_calendar_history_without_ownership_refuses_without_deletion, 'fiscal', [{}]),
        (_check_calendar_history_read_failure_precedes_source_ddl, 'fiscal', [{}]),
        (_check_calendar_metadata_commit_failure_is_reported_after_source_rebuild, 'fiscal', [{}]),
        (_check_calendar_undo_refuses_fiscal_label_format_mismatch, 'fiscal', [{}]),
        (_check_calendar_generate_history_summary_and_lookup_are_bounded, 'fiscal', [{}]),
        (_check_f1_superseded_generate_cannot_undo_current_calendar, 'fiscal', [{'stale_generation': 0}, {'stale_generation': 1}]),
        (_check_f5_legacy_calendar_hierarchy_requires_explicit_repair, 'fiscal', [{'restored': False}, {'restored': True}]),
        (_check_f1_consecutive_current_generate_undos_restore_the_history_stack, 'fiscal', [{}]),
        (_check_failed_period_edit_preserves_previous_calendar, 'fiscal', [{'entry': 'update', 'change': 'fiscal', 'failure': 'probe'}, {'entry': 'update', 'change': 'fiscal', 'failure': 'ddl'}, {'entry': 'update', 'change': 'type', 'failure': 'probe'}, {'entry': 'update', 'change': 'type', 'failure': 'ddl'}, {'entry': 'bind', 'change': 'fiscal', 'failure': 'probe'}, {'entry': 'bind', 'change': 'fiscal', 'failure': 'ddl'}, {'entry': 'bind', 'change': 'type', 'failure': 'probe'}, {'entry': 'bind', 'change': 'type', 'failure': 'ddl'}]),
        (_check_published_calendar_storage_survives_undeployed_type_change, 'fiscal', [{'entry': 'generate'}, {'entry': 'update'}, {'entry': 'bind'}]),
        (_check_manual_retail_bind_preserves_the_declared_pattern, 'retail_445', [{}]),
        (_check_generated_retail_rebind_refuses_a_conflicting_pattern, 'retail_445', [{'pattern': None}, {'pattern': '5-4-4'}]),
        (_check_type_pruning_preserves_authored_attributes_on_generated_level, 'fiscal', [{'role': 'display'}, {'role': 'filter'}, {'role': 'comparison'}]),
        (_check_calendar_remap_preserves_canonical_visibility_and_physical_type, 'fiscal', [{}]),
        (_check_calendar_period_mapping_rejects_non_integer_source_columns, 'fiscal', [{'column_type': 'text', 'entry': 'update'}, {'column_type': 'text', 'entry': 'bind'}, {'column_type': 'numeric(12, 2)', 'entry': 'update'}, {'column_type': 'numeric(12, 2)', 'entry': 'bind'}, {'column_type': 'date', 'entry': 'update'}, {'column_type': 'date', 'entry': 'bind'}]),
        (_check_calendar_source_transaction_rolls_back_failure_after_drop, 'fiscal', [{}]),
        (_check_generate_protects_migrated_direct_alias_consumers, 'fiscal', [{'consumer': 'dimension'}, {'consumer': 'hierarchy_key'}, {'consumer': 'hierarchy_attribute'}]),
        (_check_clearing_a_used_period_mapping_preserves_queries_and_health, 'fiscal', [{'entry': 'update', 'slot': 'year_column', 'provenance': 'current'}, {'entry': 'update', 'slot': 'year_column', 'provenance': 'legacy'}, {'entry': 'update', 'slot': 'month_column', 'provenance': 'current'}, {'entry': 'update', 'slot': 'month_column', 'provenance': 'legacy'}, {'entry': 'update', 'slot': 'quarter_column', 'provenance': 'current'}, {'entry': 'update', 'slot': 'quarter_column', 'provenance': 'legacy'}, {'entry': 'bind', 'slot': 'year_column', 'provenance': 'current'}, {'entry': 'bind', 'slot': 'year_column', 'provenance': 'legacy'}, {'entry': 'bind', 'slot': 'month_column', 'provenance': 'current'}, {'entry': 'bind', 'slot': 'month_column', 'provenance': 'legacy'}, {'entry': 'bind', 'slot': 'quarter_column', 'provenance': 'current'}, {'entry': 'bind', 'slot': 'quarter_column', 'provenance': 'legacy'}]),
        (_check_existing_caption_reconciles_source_metadata_and_restrictive_visibility, 'fiscal', [{'entry': 'update', 'hidden_owner': 'canonical'}, {'entry': 'update', 'hidden_owner': 'occurrence'}, {'entry': 'bind', 'hidden_owner': 'canonical'}, {'entry': 'bind', 'hidden_owner': 'occurrence'}]),
        (_check_calendar_undo_preserves_a_later_definition_edit, 'fiscal', [{'entry': 'update', 'edit': 'caption'}, {'entry': 'update', 'edit': 'mapping'}, {'entry': 'bind', 'edit': 'caption'}, {'entry': 'bind', 'edit': 'mapping'}]),
        (_check_clearing_an_unused_period_mapping_keeps_generated_levels, 'fiscal', [{'entry': 'update'}, {'entry': 'bind'}]),
        (_check_calendar_undo_requires_a_complete_definition_after_image, 'fiscal', [{}]),
        (_check_caption_metadata_reconciliation_remains_reversible, 'fiscal', [{}]),
        (_check_bug12430_new_calendar_undo_preserves_later_mapping_edits, 'fiscal', [{'entry': 'update'}, {'entry': 'bind'}]),
        (_check_bug12432_calendar_undo_preserves_later_table_names, 'fiscal', [{'reused': False, 'field': 'alias'}, {'reused': False, 'field': 'display_name'}, {'reused': True, 'field': 'alias'}, {'reused': True, 'field': 'display_name'}]),
        (_check_bug12431_alias_column_removal_cascades_after_create_and_restore, 'fiscal', [{'mode': 'created'}, {'mode': 'restored'}, {'mode': 'legacy'}]),
        (_check_generated_fiscal_period_matches_expression_after_legacy_calendar_rebuild, 'fiscal', [{}]),
        (_check_batch_fiscal_hierarchy_uses_only_declared_period_columns, 'fiscal', [
            {'occurrence': occurrence} for occurrence in ('new', 'canonical', 'alias')]),
        (_check_generated_fiscal_hierarchy_refuses_gregorian_period_remap, 'fiscal', [
            {'entry': 'update'}, {'entry': 'bind'}]),
        (_check_fiscal_hierarchy_checks_day_keys, 'fiscal', [
            {'entry': entry, 'day_key': day_key}
            for day_key in ('day_no', 'day_date') for entry in ('batch', 'update', 'bind')]),
        (_check_reconciled_fiscal_day_uses_the_joined_calendar_for_drilling, 'fiscal', [
            {'legacy': legacy, 'start': start} for legacy, start in (
                (False, 'expression'), (True, 'expression'), (False, 'expression-update'),
                (False, 'bind'), (False, 'update'), (False, 'authored'), (False, 'unrecorded'))]),
        (_check_batch_fiscal_hierarchy_reports_invalid_snowflake_mapping, 'fiscal', [{}]),
        (_check_batch_hierarchy_respects_omitted_mappings_after_rebinding_generated_calendar, 'fiscal', [{}]),
    ]
    grouped = {kind: [] for kind in _CALENDAR_TYPES}
    for check, default_type, variants in checks:
        for values in variants:
            owner = values.get("calendar_type", values.get("new_type", default_type))
            grouped[owner].append((check, values))
    async with _calendar_run(tenant_schema_pool) as run:
        for check, values in grouped[calendar_type]:
            try:
                await check(run, **values)
            except Exception as exc:
                exc.add_note(f"Calendar {calendar_type}: {check.__name__}, parameters={values!r}")
                raise
