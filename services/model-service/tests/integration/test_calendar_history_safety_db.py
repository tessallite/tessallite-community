"""Calendar replacement and history preserve source data and later authored work."""
from __future__ import annotations

import asyncio
import json
import os
import uuid
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from asyncpg import InsufficientPrivilegeError, UndefinedColumnError
import pytest
import pytest_asyncio
from fastapi import HTTPException, Request
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from shared import source_executor
from shared.auth import authority_fence
from shared.db.model_lock import acquire_model_definition_lock
from shared.db.models import (
    AggregateDefinition, CalendarHistoryProvenance, CalendarTable, ConformedDimension,
    DataSource, DataTarget, Dimension, FactGroup, FactGroupDimensionBinding, FactGroupTableBinding,
    HierarchyDefinition, HierarchyLevel, Join, Measure, Model, ModelColumn, ModelTable, ModelVersion,
    Persona, Project, ProjectConnection, SystemBase, UserDefinedAttribute,
)
from shared.model_snapshot import SNAPSHOT_SCHEMA_VERSION
from shared.model_snapshot.rehydrator import reject_retired_snapshot_fields
from shared.model_snapshot.serialiser import snapshot_model
from shared.schemas.pydantic_models import ConnectionUpdate, HierarchyBatchDateRequest, ModelTableCreate, ModelTableUpdate
from shared.security.credential_crypto import encrypt_json
from shared.semantic.calendar_dialects import emit_calendar_ddl
from src.api import calendar as calendar_api, hierarchies as hierarchies_api, tables as tables_api
from src.api import connections, import_export, versions
from src.auth.middleware import CurrentUser
from tests.integration.lock_wait import wait_for_advisory_waiter
from tests.integration.test_fiscal_calendar_lifecycle_totals_db import (
    _PRODUCTION_CALENDAR_EXECUTE_DDL, _PRODUCTION_CALENDAR_LOAD_SOURCE, _USER, _bind, _calendar_rows, _deployed_model_rows,
    _generate, _generate_with_date_hierarchy,
    _calendar_run, _lifecycle, _q, _route, _snapshot_definition, _source_rows,
)
from tests.integration.test_calendar_update_reconciliation_db import _bound_fiscal_calendar, _update
from tests.integration.test_versioning_consistency_db import _DB_URL

pytestmark = [pytest.mark.integration, pytest.mark.skipif(not _DB_URL, reason="no DB URL configured")]


@pytest_asyncio.fixture(scope="function")
async def calendar_run(tenant_schema_pool):
    async with _calendar_run(tenant_schema_pool) as run:
        yield run


@pytest.fixture
def calendar_patches(calendar_run):
    # Overrides of the lifecycle's patches must unwind before the lifecycle.
    with pytest.MonkeyPatch.context() as patcher:
        yield patcher


async def test_calendar_association_joins_each_date_to_its_own_calendar_occurrence(calendar_run):
    async with _lifecycle(calendar_run) as ctx:
        calendar = await _bind(ctx, date_column="business_day", year_column="fy_apr", month_column="per_apr")
        sale_date = await ctx.db.scalar(select(ModelColumn).where(
            ModelColumn.model_table_id == ctx.fact_id, ModelColumn.column_name == "sale_date",
        ))
        close_date = ModelColumn(model_table_id=ctx.fact_id, column_name="close_date", data_type="date")
        async with ctx.source_engine.begin() as source:
            await source.execute(text(f'ALTER TABLE "{ctx.src}".sales ADD close_date date'))
        ctx.db.add(close_date)
        await ctx.db.commit()
        sale_date_id, close_date_id = sale_date.id, close_date.id

        async def associate(column_id, **options):
            return await calendar_api.associate_calendar(
                project_id=ctx.project, model_id=ctx.model, source_id=ctx.source,
                calendar_id=calendar.id, current_user=_USER,
                body=calendar_api.CalendarAssociationRequest(source_column_id=column_id, **options),
            )

        sale_changes = await associate(sale_date_id)
        assert sale_changes.join_id is not None and sale_changes.created_alias_id is None
        fact = await ctx.db.get(ModelTable, ctx.fact_id)
        assert fact.calendar_table_id is None
        fact.calendar_table_id = calendar.id
        await ctx.db.commit()
        close_changes = await associate(close_date_id, create_alias=True, alias="close_calendar")
        assert close_changes.removed_legacy_marker
        assert (await associate(sale_date_id)).join_id is None
        assert (await associate(close_date_id, create_alias=True, alias="close_calendar")).join_id is None

        async def undo_association(changes, column_id):
            await calendar_api.undo_calendar_association(
                project_id=ctx.project, model_id=ctx.model, source_id=ctx.source,
                calendar_id=calendar.id, join_id=changes.join_id,
                source_column_id=column_id, created_alias_id=changes.created_alias_id, current_user=_USER,
            )

        await undo_association(close_changes, close_date_id)
        assert await ctx.db.get(Join, sale_changes.join_id) is not None
        assert await ctx.db.get(Join, close_changes.join_id) is None
        assert await ctx.db.get(ModelTable, close_changes.created_alias_id) is None
        close_changes = await associate(close_date_id, create_alias=True, alias="close_calendar")
        fact = await ctx.db.get(ModelTable, ctx.fact_id)
        assert fact.table_type == "fact"
        assert fact.calendar_table_id is None
        rows = (await ctx.db.execute(
            select(Join, ModelTable, ModelColumn)
            .join(ModelTable, ModelTable.id == Join.right_table_id)
            .join(ModelColumn, ModelColumn.id == Join.right_column_id)
            .where(Join.left_table_id == fact.id)
        )).all()
        assert {join.left_column_id for join, _, _ in rows} == {sale_date_id, close_date_id}
        assert len(rows) == 2
        assert all((join.join_type, join.cardinality) == ("left", "many_to_one") for join, _, _ in rows)
        assert all(table.calendar_table_id == calendar.id and key.column_name == calendar.date_column
                   for _, table, key in rows)
        canonical, canonical_key = next((table, key) for join, table, key in rows if join.left_column_id == sale_date_id)
        alias, alias_key = next((table, key) for join, table, key in rows if join.left_column_id == close_date_id)
        assert canonical.alias_of_table_id is None
        assert close_changes.created_alias_id == alias.id
        assert close_changes.join_id in {join.id for join, _, _ in rows}
        assert (alias.alias, alias.alias_of_table_id, alias_key.alias_of_column_id) == (
            "close_calendar", canonical.id, canonical_key.id,
        )

        for name, grain in (("fy_apr", "year"), ("per_apr", "month")):
            column = await ctx.db.scalar(select(ModelColumn).where(
                ModelColumn.model_table_id == canonical.id, ModelColumn.column_name == name,
            ))
            dimension = Dimension(
                model_id=ctx.model, name=name, source_column_id=column.id, is_time_dim=True, time_grain=grain,
            )
            ctx.db.add(dimension)
            await ctx.db.commit()
            with pytest.raises(HTTPException) as in_use:
                await undo_association(sale_changes, sale_date_id)
            assert in_use.value.status_code == 409
            assert await ctx.db.get(Join, sale_changes.join_id) is not None
            await ctx.db.delete(dimension)
            await ctx.db.commit()

        sale_join = await ctx.db.get(Join, sale_changes.join_id)
        sale_join.join_type = "inner"
        await ctx.db.commit()
        with pytest.raises(HTTPException) as changed:
            await undo_association(sale_changes, sale_date_id)
        assert changed.value.status_code == 409
        assert await ctx.db.get(Join, sale_changes.join_id) is not None
        sale_join.join_type = "left"
        await ctx.db.commit()

        # Both date roles remain eligible until they acquire a hierarchy.
        author = CurrentUser(
            tenant_id=_USER.tenant_id, user_id=_USER.user_id, email=_USER.user_id,
            role="tenant_admin",
        )
        available = await hierarchies_api.list_unassigned_date_columns(
            project_id=ctx.project, model_id=ctx.model, current_user=author,
        )
        assert {row.column_id for row in available} == {sale_date_id, close_date_id}
        built = await hierarchies_api.batch_create_date_hierarchies(
            project_id=ctx.project, model_id=ctx.model, current_user=_USER,
            body=HierarchyBatchDateRequest(calendar_table_id=canonical.id, column_ids=[close_date_id]),
        )
        assert (built.created_hierarchies, built.created_aliases) == (1, 0)
        hierarchy = await ctx.db.scalar(select(HierarchyDefinition).where(HierarchyDefinition.model_id == ctx.model))
        assert hierarchy.date_config["source_attribute_id"] == str(alias_key.id)
        assert alias.alias_of_table_id is None
        reject_retired_snapshot_fields(await snapshot_model(ctx.model, ctx.db))
        with pytest.raises(HTTPException) as in_use:
            await undo_association(close_changes, close_date_id)
        assert in_use.value.status_code == 409
        assert set(await ctx.db.scalars(select(Join.id).where(Join.model_id == ctx.model))) == {
            sale_changes.join_id, close_changes.join_id,
        }
        hierarchy.name = "Renamed hierarchy"
        await ctx.db.commit()
        available = await hierarchies_api.list_unassigned_date_columns(
            project_id=ctx.project, model_id=ctx.model, current_user=author,
        )
        assert {row.column_id for row in available} == {sale_date_id}
        await hierarchies_api.delete_hierarchy(
            project_id=ctx.project, model_id=ctx.model, hierarchy_id=hierarchy.id, current_user=_USER,
        )
        assert await ctx.db.get(Join, close_changes.join_id) is not None
        assert await ctx.db.get(ModelTable, close_changes.created_alias_id) is not None

        built = await hierarchies_api.batch_create_date_hierarchies(
            project_id=ctx.project, model_id=ctx.model, current_user=_USER,
            body=HierarchyBatchDateRequest(calendar_table_id=canonical.id, column_ids=[sale_date_id]),
        )
        assert (built.created_hierarchies, built.created_aliases) == (1, 0)
        with pytest.raises(HTTPException) as in_use:
            await undo_association(sale_changes, sale_date_id)
        assert in_use.value.status_code == 409
        assert "use this calendar join" in in_use.value.detail
        assert await ctx.db.get(Join, sale_changes.join_id) is not None


async def test_calendar_history_replay_rolls_back_dimension_when_association_fails(calendar_run, calendar_patches):
    async with _lifecycle(calendar_run) as ctx:
        calendar = await _bind(ctx, date_column="business_day", year_column="fy_apr")
        sale_date = await ctx.db.scalar(select(ModelColumn.id).where(
            ModelColumn.model_table_id == ctx.fact_id, ModelColumn.column_name == "sale_date",
        ))
        sessions = async_sessionmaker(ctx.db.bind, expire_on_commit=False)
        async def independent_sessions(_tenant_id):
            async with sessions() as db:
                yield db

        calendar_patches.setattr(calendar_api, "get_tenant_db", independent_sessions)
        dimension = {
            "kind": "create", "data": {"name": "Sales date", "is_time_dim": True,
                                        "source_table_id": ctx.fact_id, "source_column_name": "sale_date"},
        }

        async def replay(association, operation, **kwargs):
            return await calendar_api.replay_calendar_association(
                ctx.project, ctx.model, ctx.source, calendar.id,
                calendar_api.CalendarAssociationReplayRequest(
                    association={"source_column_id": association}, dimension=operation, **kwargs,
                ),
                request=Request({"type": "http", "headers": []}), current_user=_USER,
            )

        with pytest.raises(HTTPException):
            await replay(uuid.uuid4(), dimension)
        assert await ctx.db.scalar(select(Dimension.id).where(Dimension.model_id == ctx.model)) is None

        created = await replay(sale_date, dimension)
        join_id = created.changes.join_id
        assert join_id is not None
        undo = {"join_id": join_id}
        deletion = {"kind": "delete", "id": created.dimension_id}
        with pytest.raises(HTTPException) as refused:
            await replay(uuid.uuid4(), deletion, undo=undo)
        assert refused.value.status_code == 409
        assert await ctx.db.get(Dimension, created.dimension_id) is not None
        assert await ctx.db.get(Join, join_id) is not None

        await replay(sale_date, deletion, undo=undo)
        assert await ctx.db.get(Dimension, created.dimension_id) is None
        assert await ctx.db.get(Join, join_id) is None


@pytest.mark.parametrize("timestamp_key", [False, True], ids=["date", "timestamp"])
@pytest.mark.parametrize(("calendar_on_left", "cardinality"), [
    pytest.param(False, "many_to_one", id="many-to-one"),
    pytest.param(True, "one_to_many", id="one-to-many"),
    pytest.param(False, "one_to_one", id="one-to-one-fact-first"),
    pytest.param(True, "one_to_one", id="one-to-one-calendar-first"),
])
async def test_duplicate_calendar_keys_block_association_and_deploy(
    calendar_run, calendar_patches, timestamp_key, calendar_on_left, cardinality,
):
    """Guard Bug-16634 and Bug-16640 across both join directions."""
    from shared.db.session import SystemSessionLocal

    async with _lifecycle(calendar_run) as ctx:
        async with ctx.source_engine.begin() as source:
            if timestamp_key:
                await source.execute(text(
                    f"ALTER TABLE {_q(ctx.calendar_name)} ALTER COLUMN business_day TYPE timestamp"
                ))
        calendar = await _bind(ctx, date_column="business_day", year_column="fy_apr", month_column="per_apr")
        column_id = await ctx.db.scalar(select(ModelColumn.id).where(
            ModelColumn.model_table_id == ctx.fact_id, ModelColumn.column_name == "sale_date",
        ))

        async def associate(*, create_alias=False):
            return await calendar_api.associate_calendar(
                project_id=ctx.project, model_id=ctx.model, source_id=ctx.source,
                calendar_id=calendar.id, current_user=_USER,
                body=calendar_api.CalendarAssociationRequest(source_column_id=column_id, create_alias=create_alias),
            )

        duplicate = "business_day + INTERVAL '1 hour'" if timestamp_key else "business_day"
        async with ctx.source_engine.begin() as source:
            await source.execute(text(
                f"INSERT INTO {_q(ctx.calendar_name)} (business_day, fy_apr) "
                f"SELECT {duplicate}, fy_apr FROM {_q(ctx.calendar_name)} WHERE business_day = '2025-05-01'"
            ))
        with pytest.raises(HTTPException, match="duplicate values") as refused:
            await associate()
        assert refused.value.status_code == 422
        assert await ctx.db.scalar(select(func.count(Join.id)).where(Join.model_id == ctx.model)) == 0

        async def restore_calendar_key():
            async with ctx.source_engine.begin() as source:
                await source.execute(text(
                    f"DELETE FROM {_q(ctx.calendar_name)} WHERE business_day >= '2025-05-01' "
                    "AND business_day < '2025-05-02' AND per_apr IS NULL"
                ))

        await restore_calendar_key()
        await acquire_model_definition_lock(ctx.db, ctx.model)
        group = FactGroup(model_id=ctx.model, name="Sales", slug="sales")
        ctx.db.add(group)
        await ctx.db.flush()
        group_id = group.id
        ctx.db.add(FactGroupTableBinding(fact_group_id=group_id, model_table_id=ctx.fact_id))
        await ctx.db.flush()
        previous = ModelVersion(
            model_id=ctx.model, version_number=1, created_by="test", snapshot_json=await snapshot_model(ctx.model, ctx.db),
        )
        ctx.db.add(previous)
        await ctx.db.flush()
        previous_version_id = previous.id
        (await ctx.db.get(Model, ctx.model)).deployed_version_id = previous_version_id
        await ctx.db.commit()

        use_alias = cardinality == "one_to_one"
        changes = await associate(create_alias=use_alias)
        await acquire_model_definition_lock(ctx.db, ctx.model)
        join = await ctx.db.get(Join, changes.join_id)
        calendar_key_id = join.right_column_id
        join.cardinality = cardinality
        if calendar_on_left:
            join.left_table_id, join.right_table_id = join.right_table_id, join.left_table_id
            join.left_column_id, join.right_column_id = join.right_column_id, join.left_column_id
            join.join_type = "right"
        await ctx.db.commit()

        assert (await associate(create_alias=use_alias)).join_id is None
        if cardinality == "one_to_one":
            spine_id = await ctx.db.scalar(select(ModelTable.id).where(
                ModelTable.calendar_table_id == calendar.id, ModelTable.alias_of_table_id.is_(None),
            ))
            built = await hierarchies_api.batch_create_date_hierarchies(
                project_id=ctx.project, model_id=ctx.model, current_user=_USER,
                body=HierarchyBatchDateRequest(calendar_table_id=spine_id, column_ids=[column_id]),
            )
            assert (built.created_hierarchies, built.created_aliases) == (1, 0)
            hierarchy = await ctx.db.scalar(select(HierarchyDefinition).where(HierarchyDefinition.model_id == ctx.model))
            assert hierarchy.date_config["source_attribute_id"] == str(calendar_key_id)
        assert set(await ctx.db.scalars(select(Join.id).where(Join.model_id == ctx.model))) == {changes.join_id}

        await acquire_model_definition_lock(ctx.db, ctx.model)
        if use_alias:
            # Hierarchy creation converts the joined alias into the table owning the published levels.
            ctx.db.add(FactGroupTableBinding(fact_group_id=group_id, model_table_id=changes.created_alias_id))
            await ctx.db.flush()
        version = ModelVersion(
            model_id=ctx.model, version_number=2, created_by="test", snapshot_json=await snapshot_model(ctx.model, ctx.db),
        )
        ctx.db.add(version)
        await ctx.db.commit()

        async with ctx.source_engine.begin() as source:
            await source.execute(text(
                f"INSERT INTO {_q(ctx.calendar_name)} (business_day, fy_apr) "
                f"SELECT {duplicate}, fy_apr FROM {_q(ctx.calendar_name)} WHERE business_day = '2025-05-01'"
            ))

        async def tenant_sessions(_tenant_id):
            async with async_sessionmaker(ctx.db.bind, expire_on_commit=False)() as session:
                yield session

        calendar_patches.setattr(versions, "get_tenant_db", tenant_sessions)
        calendar_patches.setattr(versions, "_evict_query_router_cache", AsyncMock())
        calendar_patches.setattr(versions, "emit_webhook", AsyncMock())
        calendar_patches.setattr(versions, "_kick_aggregate_rebuild", lambda *_: None)
        calendar_patches.setattr(versions, "trigger_predictive_cold_start", AsyncMock())
        user = CurrentUser(tenant_id=_USER.tenant_id, user_id=_USER.user_id, email="author@example.test",
                           role="tenant_admin", roles=["tenant_admin"])

        async def deploy():
            async with SystemSessionLocal() as system:
                return await versions.deploy_model(
                    ctx.project, ctx.model, versions.DeployBody(version_id=version.id),
                    current_user=user, system_db=system,
                )

        with pytest.raises(HTTPException, match="duplicate values") as refused:
            await deploy()
        assert refused.value.status_code == 422
        assert await ctx.db.scalar(select(Model.deployed_version_id).where(Model.id == ctx.model)) == previous_version_id
        await restore_calendar_key()
        if cardinality != "one_to_one":
            async with ctx.source_engine.begin() as source:
                await source.execute(text(
                    f"INSERT INTO {_q(f'{ctx.src}.sales')} SELECT * FROM {_q(f'{ctx.src}.sales')} "
                    "WHERE sale_date = '2025-05-01'"
                ))
        # A model is metadata: a source that does not answer leaves the key unmeasured.
        with pytest.MonkeyPatch.context() as offline:
            offline.setattr(calendar_api, "execute_source_sql", AsyncMock(side_effect=ConnectionError("no route")))
            assert (await deploy())["deployed_version_id"] == str(version.id)
        # Bug-17884: a slow source must not hold up other writers of the model.
        order = []
        read_source, take_fence = calendar_api.execute_source_sql, authority_fence.acquire_authority_fence

        async def record_source_read(*args, **kwargs):
            if kwargs.get("purpose") == "calendar_join_validation":
                order.append("key check")
            return await read_source(*args, **kwargs)

        async def record_fence(*args, **kwargs):
            order.append("lock")
            return await take_fence(*args, **kwargs)

        calendar_patches.setattr(calendar_api, "execute_source_sql", record_source_read)
        calendar_patches.setattr(authority_fence, "acquire_authority_fence", record_fence)
        assert (await deploy())["deployed_version_id"] == str(version.id)
        # Publication may take its locks a second time, after it replays recorded queries.
        assert order[0] == "key check" and set(order[1:]) == {"lock"}, order
        assert await ctx.db.scalar(select(Model.deployed_version_id).where(Model.id == ctx.model)) == version.id

        # An import that publishes at once reads the source before its locks as well.
        order.clear()
        calendar_patches.setattr(import_export, "get_tenant_db", tenant_sessions)
        calendar_patches.setattr(import_export, "enforce_import_model_cap", AsyncMock())
        calendar_patches.setattr(import_export, "trigger_model_refresh", AsyncMock())
        async with SystemSessionLocal() as system:
            imported = await import_export.import_model(
                ctx.project, import_export.ImportRequest(
                    bundle=import_export.ExportBundle(
                        schema_version=SNAPSHOT_SCHEMA_VERSION, export_format=import_export.EXPORT_FORMAT,
                        exported_at=datetime.now(timezone.utc), exported_from={"model_id": str(ctx.model)},
                        model_display_name="Copy", model_slug="calendar-copy", snapshot=version.snapshot_json,
                    ),
                    target_project_id=ctx.project, deploy_immediately=True,
                    connection_mapping={str(ctx.connection.id): str(ctx.connection.id)},
                ), current_user=user, system_db=system,
            )
        assert imported.deployed_version_id is not None
        assert order[0] == "key check" and set(order[1:]) == {"lock"}, order


@pytest.mark.parametrize("authoring_path", ["association", "date-intelligence"])
async def test_calendar_authoring_creates_join_when_existing_relationship_is_to_many(calendar_run, authoring_path):
    """Guard Bug-16640 when the existing join can multiply rows."""
    async with _lifecycle(calendar_run) as ctx:
        calendar = await _bind(ctx, date_column="business_day", year_column="fy_apr", month_column="per_apr")
        column_id = await ctx.db.scalar(select(ModelColumn.id).where(
            ModelColumn.model_table_id == ctx.fact_id, ModelColumn.column_name == "sale_date",
        ))

        async def associate():
            return await calendar_api.associate_calendar(
                project_id=ctx.project, model_id=ctx.model, source_id=ctx.source,
                calendar_id=calendar.id, current_user=_USER,
                body=calendar_api.CalendarAssociationRequest(source_column_id=column_id),
            )

        original_join = await ctx.db.get(Join, (await associate()).join_id)
        original_join_id, spine_id = original_join.id, original_join.right_table_id
        await acquire_model_definition_lock(ctx.db, ctx.model)
        original_join.cardinality = "one_to_many"
        await ctx.db.commit()
        if authoring_path == "association":
            assert (await associate()).created_alias_id is not None
        else:
            built = await hierarchies_api.batch_create_date_hierarchies(
                project_id=ctx.project, model_id=ctx.model, current_user=_USER,
                body=HierarchyBatchDateRequest(
                    calendar_table_id=spine_id, column_ids=[column_id],
                ),
            )
            assert (built.created_hierarchies, built.created_aliases) == (1, 1)

        new_join = await ctx.db.scalar(select(Join).where(Join.model_id == ctx.model, Join.id != original_join_id))
        assert (new_join.left_column_id, new_join.cardinality) == (column_id, "many_to_one")
        assert new_join.right_table_id != spine_id


async def test_publication_checks_join_to_unbound_calendar_companion(calendar_run):
    """Guard Bug-16640 for a calendar companion without a registration ID."""
    async with _lifecycle(calendar_run) as ctx:
        await acquire_model_definition_lock(ctx.db, ctx.model)
        spine = ModelTable(
            model_id=ctx.model, source_id=ctx.source, physical_name=ctx.calendar_name,
            alias="calendar", display_name="Calendar", table_type="calendar",
        )
        ctx.db.add(spine)
        await ctx.db.flush()
        ctx.db.add(ModelColumn(model_table_id=spine.id, column_name="business_day", data_type="date"))
        column_id = await ctx.db.scalar(select(ModelColumn.id).where(
            ModelColumn.model_table_id == ctx.fact_id, ModelColumn.column_name == "sale_date",
        ))
        await ctx.db.commit()
        built = await hierarchies_api.batch_create_date_hierarchies(
            project_id=ctx.project, model_id=ctx.model, current_user=_USER,
            body=HierarchyBatchDateRequest(grain="y_m_d", calendar_table_id=spine.id, column_ids=[column_id]),
        )
        assert (built.created_hierarchies, built.created_aliases) == (1, 1)
        snapshot = await snapshot_model(ctx.model, ctx.db)

        async with ctx.source_engine.begin() as source:
            await source.execute(text(
                f"INSERT INTO {_q(ctx.calendar_name)} SELECT * FROM {_q(ctx.calendar_name)} "
                "WHERE business_day = '2025-05-01'"
            ))
        with pytest.raises(HTTPException, match="duplicate values") as refused:
            await calendar_api.validate_calendar_publication_keys(
                ctx.db, project_id=ctx.project, snapshot=snapshot, current_user=_USER,
            )
        assert refused.value.status_code == 422


async def test_generate_and_publication_ignore_unprobeable_table_in_another_schema(calendar_run, calendar_patches):
    async with _lifecycle(calendar_run) as ctx:
        await _generate(ctx, 4)
        snapshot = await snapshot_model(ctx.model, ctx.db)
        # The ordinary table uses a separate connection that cannot be
        # probed. Its qualified relation already rules out the Generate target.
        other = ProjectConnection(
            project_id=ctx.project, display_name="Other source", connection_type="postgresql",
            encrypted_credentials=encrypt_json({}), config={},
        )
        ctx.db.add(other)
        await ctx.db.flush()
        other_source_id = str(uuid.uuid4())
        snapshot["data_sources"].append({
            "id": other_source_id, "project_connection_id": str(other.id),
        })
        fact = next(row for row in snapshot["tables"] if row["id"] == str(ctx.fact_id))
        fact.update(physical_name="other_schema.fin_cal", source_id=other_source_id)
        snapshot["tables"] = [fact]
        snapshot["calendar_tables"] = []
        version = ModelVersion(model_id=ctx.model, version_number=1, created_by="test", snapshot_json=snapshot)
        ctx.db.add(version)
        await ctx.db.flush()
        (await ctx.db.get(Model, ctx.model)).deployed_version_id = version.id
        await ctx.db.commit()
        probe = calendar_api.physical_table_storage_key

        async def unavailable_elsewhere(connection, name, **kwargs):
            if connection.id == other.id:
                raise InsufficientPrivilegeError("source location unavailable")
            return await probe(connection, name, **kwargs)

        calendar_patches.setattr(calendar_api, "physical_table_storage_key", unavailable_elsewhere)
        await calendar_api.validate_calendar_publication_keys(
            ctx.db, project_id=ctx.project, snapshot=snapshot, current_user=_USER,
        )
        assert (await _generate(ctx, 7)).fiscal_year_start_month == 7


@pytest.mark.parametrize(("publisher", "build"), [
    ("deploy", "rebuild"), ("import", "rebuild"), ("revert", "rebuild"),
    ("deploy", "create"), ("deploy", "rollback"), ("import", "rollback"),
])
async def test_publication_waits_for_calendar_storage(calendar_run, calendar_patches, publisher, build):
    monkeypatch = calendar_patches
    async with _lifecycle(calendar_run) as ctx:
        async with ctx.source_engine.begin() as system:
            await system.exec_driver_sql("CREATE SCHEMA IF NOT EXISTS tess_system")
            await system.run_sync(SystemBase.metadata.create_all)
        existing = build == "rebuild"
        failed_fill = build == "rollback"
        if existing:
            await _generate(ctx, 4)
        else:
            ctx.calendar_name = f"{ctx.src}.new_calendar"
            ctx.db.add(ModelTable(
                model_id=ctx.model, source_id=ctx.source, table_type="dimension",
                physical_name=ctx.calendar_name, alias="new_calendar", display_name="New Calendar",
            ))
            await ctx.db.commit()
        group = FactGroup(model_id=ctx.model, name="Sales", slug="sales")
        ctx.db.add(group)
        await ctx.db.flush()
        ctx.db.add(FactGroupTableBinding(fact_group_id=group.id, model_table_id=ctx.fact_id))
        await ctx.db.flush()
        snapshot = await snapshot_model(ctx.model, ctx.db)
        version = ModelVersion(
            model_id=ctx.model, version_number=1, created_by="test", snapshot_json=snapshot,
        )
        ctx.db.add(version)
        deployed_before = None
        if publisher == "revert":
            baseline = ModelVersion(
                model_id=ctx.model, version_number=2, created_by="test",
                snapshot_json={**snapshot, "calendar_tables": [], "tables": [
                    row for row in snapshot["tables"] if row["id"] == str(ctx.fact_id)
                ]},
            )
            ctx.db.add(baseline)
            await ctx.db.flush()
            deployed_before = baseline.id
            (await ctx.db.get(Model, ctx.model)).deployed_version_id = deployed_before
        await ctx.db.commit()
        version_id = version.id

        schema = await ctx.db.scalar(text("SELECT current_schema()"))
        tenant_pool = create_async_engine(
            _DB_URL, pool_size=1, max_overflow=0,
            connect_args={"server_settings": {"search_path": schema}},
        )
        sessions = async_sessionmaker(tenant_pool, expire_on_commit=False)
        async def independent_sessions(_tenant_id):
            async with sessions() as db:
                yield db

        user = CurrentUser(tenant_id=_USER.tenant_id, user_id=_USER.user_id, email="author@example.test",
                           role="tenant_admin", roles=["tenant_admin"])
        loop = asyncio.get_running_loop()
        rebuild_fence, publisher_pid = loop.create_future(), loop.create_future()
        population, complete_population = asyncio.Event(), asyncio.Event()
        source_rolled_back, report_failure = asyncio.Event(), asyncio.Event()
        lock_storage = authority_fence.lock_calendar_storage
        execute_ddl = calendar_api._execute_ddl

        async def observe_storage_lock(db, *, tenant_id, shared=False):
            if shared and not publisher_pid.done():
                publisher_pid.set_result(await db.scalar(select(func.pg_backend_pid())))
            await lock_storage(db, tenant_id=tenant_id, shared=shared)
            if not shared and not rebuild_fence.done():
                rebuild_fence.set_result(db)

        async def pause_source_write(connection, ddl, db, **kwargs):
            population.set()
            await complete_population.wait()
            if not failed_fill:
                await execute_ddl(connection, ddl, db, **kwargs)
                return
            try:
                await execute_ddl(connection, ddl + "SELECT injected_invalid_calendar_ddl;", db, **kwargs)
            except UndefinedColumnError:
                source_rolled_back.set()
                await report_failure.wait()
                raise

        async def publish():
            from shared.db.session import SystemSessionLocal

            async with SystemSessionLocal() as system_db:
                if publisher in {"deploy", "revert"}:
                    if publisher == "revert":
                        await versions.revert_to_version(
                            ctx.project, ctx.model, version_id, versions.RevertBody(confirm=str(version_id)),
                            current_user=user, system_db=system_db,
                        )
                        async with sessions() as db:
                            return ctx.model, await db.scalar(select(Model.deployed_version_id).where(Model.id == ctx.model))
                    result = await versions.deploy_model(
                        ctx.project, ctx.model, versions.DeployBody(version_id=version_id),
                        current_user=user, system_db=system_db,
                    )
                    return ctx.model, uuid.UUID(result["deployed_version_id"])

                bundle = import_export.ExportBundle(
                    schema_version=SNAPSHOT_SCHEMA_VERSION,
                    export_format=import_export.EXPORT_FORMAT, exported_at=datetime.now(timezone.utc),
                    exported_from={"model_id": str(ctx.model)}, model_display_name="Copy",
                    model_slug="calendar-copy", snapshot=snapshot,
                )
                result = await import_export.import_model(
                    ctx.project, import_export.ImportRequest(
                        bundle=bundle, target_project_id=ctx.project, deploy_immediately=True,
                        connection_mapping={str(ctx.connection.id): str(ctx.connection.id)},
                    ), current_user=user, system_db=system_db,
                )
                return result.model_id, result.deployed_version_id

        monkeypatch.setattr(calendar_api, "get_tenant_db", independent_sessions)
        monkeypatch.setattr(calendar_api, "_execute_ddl", pause_source_write)
        monkeypatch.setattr(authority_fence, "lock_calendar_storage", observe_storage_lock)
        monkeypatch.setattr(versions, "get_tenant_db", independent_sessions)
        monkeypatch.setattr(versions, "_evict_query_router_cache", AsyncMock())
        monkeypatch.setattr(versions, "emit_webhook", AsyncMock())
        monkeypatch.setattr(versions, "_kick_aggregate_rebuild", lambda *_: None)
        monkeypatch.setattr(versions, "trigger_predictive_cold_start", AsyncMock())
        monkeypatch.setattr(import_export, "get_tenant_db", independent_sessions)
        monkeypatch.setattr(import_export, "enforce_import_model_cap", AsyncMock())
        monkeypatch.setattr(import_export, "trigger_model_refresh", AsyncMock())

        generate = asyncio.create_task(_generate(ctx, 7, confirm_rebuild=False))
        publication = None
        try:
            await asyncio.wait_for(population.wait(), 5)
            publication = asyncio.create_task(publish())
            fence = await asyncio.wait_for(rebuild_fence, 5)
            done, _ = await asyncio.wait({publisher_pid, publication}, timeout=5, return_when=asyncio.FIRST_COMPLETED)
            assert publisher_pid in done, (
                publication.exception() if publication.done() else "Publication never reached its calendar fence"
            )
            await wait_for_advisory_waiter(fence, publication, publisher_pid.result())
            assert await ctx.db.scalar(select(Model.deployed_version_id).where(Model.id == ctx.model)) == deployed_before
            complete_population.set()
            if failed_fill:
                await asyncio.wait_for(source_rolled_back.wait(), 5)
                await wait_for_advisory_waiter(fence, publication, publisher_pid.result())
                report_failure.set()
                with pytest.raises(HTTPException) as refused:
                    await asyncio.wait_for(generate, 10)
                assert refused.value.detail["code"] == "CALENDAR_BUILD_FAILED"
                assert await ctx.db.scalar(select(CalendarTable.fiscal_year_start_month).where(
                    CalendarTable.data_source_id == ctx.source,
                )) == (4 if existing else None)
            else:
                assert (await asyncio.wait_for(generate, 10)).fiscal_year_start_month == 7
            published_model, published_version = await asyncio.wait_for(publication, 10)
            assert published_version is not None and published_version != deployed_before
            assert await ctx.db.scalar(select(Model.deployed_version_id).where(Model.id == published_model)) == published_version
            async with ctx.source_engine.connect() as source:
                if failed_fill:
                    assert await source.scalar(text("SELECT to_regclass(:table)"), {"table": ctx.calendar_name}) is None
                else:
                    assert await source.scalar(text(
                        f"SELECT year_no FROM {_q(ctx.calendar_name)} WHERE date_key = '2025-05-01'"
                    )) == 2024
        finally:
            tasks = [task for task in (generate, publication) if task is not None]
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await tenant_pool.dispose()


async def test_generate_preserves_table_when_source_identity_is_unavailable(calendar_run, calendar_patches):
    async with _lifecycle(calendar_run) as ctx:
        await _generate(ctx, 4)
        endpoint = make_url(_DB_URL)
        role = f"calendar_{uuid.uuid4().hex}"
        async with ctx.source_engine.begin() as source:
            await source.execute(text(f"CREATE ROLE {role} LOGIN PASSWORD 'calendar-test'"))
            public_execute = await source.scalar(text("""
                SELECT has_function_privilege(:role, 'pg_catalog.pg_control_system()', 'EXECUTE')
            """), {"role": role})
            if public_execute:
                await source.execute(text("REVOKE EXECUTE ON FUNCTION pg_catalog.pg_control_system() FROM PUBLIC"))
            await source.execute(text(f"GRANT USAGE, CREATE ON SCHEMA {_q(ctx.src)} TO {role}"))
            await source.execute(text(f"ALTER TABLE {_q(ctx.calendar_name)} OWNER TO {role}"))
        ctx.connection.encrypted_credentials = encrypt_json({
            "host": endpoint.host, "port": endpoint.port, "database": endpoint.database,
            "username": role, "password": "calendar-test",
        })
        calendar_patches.setattr(calendar_api, "_execute_ddl", _PRODUCTION_CALENDAR_EXECUTE_DDL)
        try:
            async with ctx.source_engine.connect() as source:
                table = text("SELECT to_regclass(:name)::oid")
                params = {"name": ctx.calendar_name}
                original = await source.scalar(table, params)
                with pytest.raises(HTTPException) as refused:
                    await _generate(ctx, 7)
                assert refused.value.status_code == 503
                assert isinstance(refused.value.__cause__, InsufficientPrivilegeError)
                assert await source.scalar(table, params) == original
                assert await source.scalar(text(
                    f"SELECT year_no FROM {_q(ctx.calendar_name)} WHERE date_key = '2025-05-01'"
                )) == 2025
        finally:
            async with ctx.source_engine.begin() as source:
                if public_execute:
                    await source.execute(text("GRANT EXECUTE ON FUNCTION pg_catalog.pg_control_system() TO PUBLIC"))
                await source.execute(text(f"ALTER TABLE {_q(ctx.calendar_name)} OWNER TO CURRENT_USER"))
                await source.execute(text(f"REVOKE ALL ON SCHEMA {_q(ctx.src)} FROM {role}"))
                await source.execute(text(f"DROP ROLE {role}"))


async def test_redshift_calendar_storage_follows_effective_identifier_case(calendar_run, monkeypatch):
    async with _lifecycle(calendar_run) as ctx:
        await _generate(ctx, 1, calendar_type="standard")
        snapshot = await snapshot_model(ctx.model, ctx.db)
        connection = await ctx.db.get(ProjectConnection, ctx.connection.id)
        connection.connection_type = "redshift"
        await ctx.db.commit()
        case_sensitive = False

        class RedshiftCatalog:
            async def fetch_one(self, sql):
                if sql.startswith("SHOW "):
                    return {"enable_case_sensitive_identifier": "on" if case_sensitive else "off"}
                return {"namespace_id": "namespace", "database_name": "analytics", "schema_name": "public"}

        @asynccontextmanager
        async def redshift_source(*_args, **_kwargs):
            yield RedshiftCatalog()

        monkeypatch.setattr(source_executor, "open_source_connection", redshift_source)
        writer_name = f"ANALYTICS.{ctx.calendar_name.upper()}"
        storage = await calendar_api.physical_table_storage_key(
            connection, writer_name, tenant_session=ctx.db, tenant_id=_USER.tenant_id,
        )
        version = ModelVersion(model_id=ctx.model, version_number=1, created_by="test", snapshot_json=snapshot)
        ctx.db.add(version)
        await ctx.db.flush()
        (await ctx.db.get(Model, ctx.model)).deployed_version_id = version.id
        await ctx.db.commit()
        with pytest.raises(HTTPException) as rebuild:
            await calendar_api._refuse_published_calendar_rebuild(
                ctx.db, storage=storage, qualified_name=writer_name, tenant_id=_USER.tenant_id,
            )
        assert rebuild.value.detail["code"] == "CALENDAR_PUBLISHED_STORAGE_IN_USE"

        case_sensitive = True
        different = await calendar_api.physical_table_storage_key(
            connection, writer_name, tenant_session=ctx.db, tenant_id=_USER.tenant_id,
        )
        await calendar_api._refuse_published_calendar_rebuild(
            ctx.db, storage=different, qualified_name=writer_name, tenant_id=_USER.tenant_id,
        )


@pytest.mark.parametrize("source_outcome", [
    "drop_denied", "fill_response_lost", "rebuild_cleanup_failed", "extension_cleanup_failed",
])
async def test_failed_build_reports_source_outcome(calendar_run, calendar_patches, source_outcome):
    monkeypatch = calendar_patches
    cleanup_failed = source_outcome in {"rebuild_cleanup_failed", "extension_cleanup_failed"}
    extending = source_outcome == "extension_cleanup_failed"
    async with _lifecycle(calendar_run) as ctx:
        await _generate(ctx, 4)
        execute_ddl = calendar_api._execute_ddl

        async def refuse_drop(connection, ddl, db, **kwargs):
            if ddl.startswith("DROP"):
                raise InsufficientPrivilegeError("permission denied")
            assert source_outcome == "fill_response_lost"
            await execute_ddl(connection, ddl, db, **kwargs)
            raise ConnectionError("source response lost")

        open_source_connection = source_executor.open_source_connection

        @asynccontextmanager
        async def fail_source_cleanup(connection, *, purpose, **kwargs):
            async with open_source_connection(connection, purpose=purpose, **kwargs) as source:
                yield source
            if purpose == "calendar_ddl":
                raise InsufficientPrivilegeError("permission denied during pool reset")

        if cleanup_failed:
            monkeypatch.setattr(source_executor, "open_source_connection", fail_source_cleanup)
            monkeypatch.setattr(calendar_api, "_execute_ddl", _PRODUCTION_CALENDAR_EXECUTE_DDL)
        else:
            monkeypatch.setattr(calendar_api, "_execute_ddl", refuse_drop)
        with pytest.raises(HTTPException) as refused:
            if extending:
                await calendar_api.auto_create_calendar(
                    ctx.project, ctx.model, ctx.source,
                    calendar_api.CalendarAutoCreateRequest(
                        table_name=ctx.calendar_name, calendar_type="fiscal", fiscal_year_start_month=4,
                        start_date=date(2026, 1, 1), end_date=date(2026, 1, 1), extend_existing=True,
                    ),
                    current_user=_USER,
                )
            elif source_outcome == "fill_response_lost":
                await _generate(ctx, 7)
            else:
                await _generate(ctx, 1, calendar_type="standard")
        async with ctx.source_engine.connect() as source:
            if cleanup_failed:
                assert refused.value.detail["code"] == (
                    "CALENDAR_EXTENSION_FAILED" if extending else "CALENDAR_BUILD_FAILED"
                )
                assert "committed before source cleanup failed" in refused.value.detail["message"]
            else:
                expected_code = ("CALENDAR_BUILD_FAILED" if source_outcome == "fill_response_lost"
                                 else "CALENDAR_DROP_NOT_PERMITTED")
                assert refused.value.detail["code"] == expected_code
            assert await source.scalar(text(
                f"SELECT year_no FROM {_q(ctx.calendar_name)} WHERE date_key = '2025-05-01'"
            )) == (2024 if source_outcome == "fill_response_lost" else 2025)
            if extending:
                assert await source.scalar(text(
                    f"SELECT year_no FROM {_q(ctx.calendar_name)} WHERE date_key = '2026-01-01'"
                )) == 2025

        assert await ctx.db.scalar(select(CalendarTable.fiscal_year_start_month).where(
            CalendarTable.data_source_id == ctx.source,
        )) == 4


@pytest.mark.parametrize(("binding", "confirmed"), [("manual", True), ("ordinary", True), ("manual", False)])
async def test_publication_accepts_saved_calendar_after_another_connection_rebuilds(
    calendar_run, calendar_patches, binding, confirmed,
):
    monkeypatch = calendar_patches
    from shared.source_pool import close_all_pools, reset_pool_manager_state

    async with _lifecycle(calendar_run) as ctx:
        from shared.db.session import SystemSessionLocal

        async with ctx.source_engine.begin() as system:
            await system.exec_driver_sql("CREATE SCHEMA IF NOT EXISTS tess_system")
            await system.run_sync(SystemBase.metadata.create_all)
        await _bind(ctx, date_column="business_day", year_column="fy_apr", calendar_type="standard")
        group = FactGroup(model_id=ctx.model, name="Sales", slug="sales")
        ctx.db.add(group)
        await ctx.db.flush()
        ctx.db.add(FactGroupTableBinding(fact_group_id=group.id, model_table_id=ctx.fact_id))
        await ctx.db.flush()

        standard = await snapshot_model(ctx.model, ctx.db)
        if binding == "ordinary":
            standard["calendar_tables"] = []
            for table in standard["tables"]:
                if table.get("calendar_table_id"):
                    table.update(calendar_table_id=None, table_type="dim_detail")
        stale = ModelVersion(model_id=ctx.model, version_number=1, created_by="test", snapshot_json=standard)
        writer_project = Project(slug="calendar-writer", display_name="Calendar writer")
        ctx.db.add_all([stale, writer_project])
        await ctx.db.flush()
        endpoint = make_url(_DB_URL)
        writer = ProjectConnection(
            project_id=writer_project.id, display_name="Calendar writer", connection_type="postgresql",
            config={"host": os.environ.get("TESSALLITE_CALENDAR_TEST_SOURCE_ALIAS", endpoint.host),
                    "port": str(endpoint.port), "database": endpoint.database,
                    "schema": ctx.src, "write_access": True},
            encrypted_credentials=encrypt_json({"username": endpoint.username, "password": endpoint.password}),
        )
        generator = Model(project_id=writer_project.id, slug="generator", display_name="Generator", seed="test")
        ctx.db.add(writer)
        ctx.db.add(generator)
        await ctx.db.flush()
        source = DataSource(
            model_id=generator.id, project_connection_id=writer.id,
            source_type="postgresql", display_name="Calendar source", default_schema=ctx.src, config={},
        )
        ctx.db.add(source)
        await ctx.db.commit()
        source_id, generator_id = source.id, generator.id
        stale_id = stale.id

        sessions = async_sessionmaker(ctx.db.bind, expire_on_commit=False, info={"tenant_id": _USER.tenant_id})

        async def independent_sessions(_tenant_id):
            async with sessions() as db:
                yield db

        monkeypatch.setattr(calendar_api, "_load_source_with_connection", _PRODUCTION_CALENDAR_LOAD_SOURCE)
        monkeypatch.setattr(calendar_api, "get_tenant_db", independent_sessions)
        monkeypatch.setattr(calendar_api, "_execute_ddl", _PRODUCTION_CALENDAR_EXECUTE_DDL)
        monkeypatch.setattr(versions, "get_tenant_db", independent_sessions)
        monkeypatch.setattr(versions, "_evict_query_router_cache", AsyncMock())
        monkeypatch.setattr(versions, "emit_webhook", AsyncMock())
        monkeypatch.setattr(versions, "_kick_aggregate_rebuild", lambda *_: None)
        monkeypatch.setattr(versions, "trigger_predictive_cold_start", AsyncMock())

        async def generate_july():
            try:
                return await calendar_api.auto_create_calendar(
                    writer_project.id, generator_id, source_id,
                    calendar_api.CalendarAutoCreateRequest(
                        table_name="fin_cal", calendar_type="fiscal", fiscal_year_start_month=7,
                        start_date=date(2023, 1, 1), end_date=date(2025, 12, 31), confirm_rebuild=True,
                    ),
                    current_user=_USER,
                )
            finally:
                try:
                    await close_all_pools()
                finally:
                    reset_pool_manager_state()

        matching = None
        if confirmed:
            generated = await generate_july()
            assert generated.fiscal_year_start_month == 7
        if confirmed and binding == "manual":
            july = deepcopy(standard)
            definition = (await snapshot_model(generator_id, ctx.db))["calendar_tables"][0]
            definition["id"] = standard["calendar_tables"][0]["id"]
            definition["data_source_id"] = str(ctx.source)
            july["calendar_tables"] = [definition]
            matching = ModelVersion(model_id=ctx.model, version_number=2, created_by="test", snapshot_json=july)
            ctx.db.add(matching)
            await ctx.db.commit()
        if not confirmed:
            with patch.object(calendar_api, "_calendar_table_after_images", side_effect=RuntimeError("attachment failed")):
                with pytest.raises(RuntimeError, match="attachment failed"):
                    await generate_july()
        async with ctx.source_engine.connect() as physical:
            assert await physical.scalar(text(
                f"SELECT year_no FROM {_q(ctx.calendar_name)} WHERE date_key = '2025-05-01'"
            )) == 2024

        user = CurrentUser(tenant_id=_USER.tenant_id, user_id=_USER.user_id, email="author@example.test",
                           role="tenant_admin", roles=["tenant_admin"])

        async def publish(version_id):
            async with SystemSessionLocal() as system:
                return await versions.deploy_model(
                    ctx.project, ctx.model, versions.DeployBody(version_id=version_id),
                    current_user=user, system_db=system,
                )

        assert (await publish(stale_id))["deployed_version_id"] == str(stale_id)
        if matching is not None:
            assert (await publish(matching.id))["deployed_version_id"] == str(matching.id)
        with pytest.raises(HTTPException) as rebuild:
            await generate_july()
        assert rebuild.value.detail["code"] == "CALENDAR_PUBLISHED_STORAGE_IN_USE"


async def test_rebuild_refuses_a_calendar_published_after_initial_check(calendar_run, monkeypatch):
    async with _lifecycle(calendar_run) as ctx:
        await _generate(ctx, 4)
        version = ModelVersion(model_id=ctx.model, version_number=1, created_by="test",
                               snapshot_json=await snapshot_model(ctx.model, ctx.db))
        ctx.db.add(version)
        await ctx.db.commit()
        version_id = version.id
        guard = calendar_api._guard_calendar_build

        @asynccontextmanager
        async def publish_before_guard(*args):
            async with async_sessionmaker(ctx.db.bind)() as db:
                await authority_fence.acquire_authority_fence(
                    db, tenant_id=_USER.tenant_id, exclusive=False, project_id=ctx.project,
                )
                model = await db.get(Model, ctx.model)
                model.deployed_version_id = version_id
                await db.commit()
            async with guard(*args):
                yield

        monkeypatch.setattr(calendar_api, "_guard_calendar_build", publish_before_guard)
        with pytest.raises(HTTPException) as refused:
            await _generate(ctx, 7, confirm_rebuild=False)
        assert refused.value.detail["code"] == "CALENDAR_PUBLISHED_STORAGE_IN_USE"
        async with ctx.source_engine.connect() as source:
            assert await source.scalar(text(
                f"SELECT year_no FROM {_q(ctx.calendar_name)} WHERE date_key = '2025-05-01'"
            )) == 2025


@pytest.mark.parametrize(
    ("rebuilt_start", "rebuilt_end"),
    [(4, date(2025, 12, 31)), (7, date(2025, 12, 31)), (4, date(2025, 11, 30))],
    ids=["compatible", "wrong-periods", "truncated-date-range"],
)
async def test_connection_repoint_waits_for_calendar_rebuild(
    calendar_run, calendar_patches, rebuilt_start, rebuilt_end,
):
    from shared.db.session import SystemSessionLocal

    async with _lifecycle(calendar_run) as ctx:
        await _generate(ctx, 4)
        admin = CurrentUser(tenant_id=_USER.tenant_id, user_id=_USER.user_id,
                            email="author@example.test", role="tenant_admin")
        old_schema = ctx.src + "_baseline"
        async with ctx.source_engine.begin() as source:
            old_table = _q(f"{old_schema}.fin_cal")
            await source.execute(text(f"DROP TABLE {old_table}"))
            await source.execute(text(f"CREATE TABLE {old_table} AS TABLE {_q(ctx.calendar_name)}"))
        reader = ProjectConnection(
            project_id=ctx.project, display_name="Published reader", connection_type="postgresql",
            encrypted_credentials=ctx.connection.encrypted_credentials, config={"schema": old_schema},
        )
        ctx.db.add(reader)
        await ctx.db.flush()
        reader_id = reader.id
        snapshot = await snapshot_model(ctx.model, ctx.db)
        snapshot["data_sources"][0]["project_connection_id"] = str(reader_id)
        snapshot["calendar_tables"][0]["table_name"] = "fin_cal"
        for table in snapshot["tables"]:
            if table["physical_name"] == ctx.calendar_name:
                table["physical_name"] = "fin_cal"
        version = ModelVersion(model_id=ctx.model, version_number=1, created_by="test", snapshot_json=snapshot)
        ctx.db.add(version)
        await ctx.db.flush()
        (await ctx.db.get(Model, ctx.model)).deployed_version_id = version.id
        await ctx.db.commit()

        sessions = async_sessionmaker(ctx.db.bind, expire_on_commit=False, info={"tenant_id": _USER.tenant_id})

        async def independent_sessions(_tenant_id):
            async with sessions() as db:
                yield db

        holder = asyncio.get_running_loop().create_future()
        waiter_pid = asyncio.get_running_loop().create_future()
        write_ready, allow_write = asyncio.Event(), asyncio.Event()
        lock_storage = authority_fence.lock_calendar_storage
        execute_ddl = calendar_api._execute_ddl

        async def observe_lock(db, *, tenant_id, shared=False):
            if holder.done() and not waiter_pid.done():
                waiter_pid.set_result(await db.scalar(select(func.pg_backend_pid())))
            await lock_storage(db, tenant_id=tenant_id, shared=shared)
            if not shared and not holder.done():
                holder.set_result(db)

        async def pause_write(*args, **kwargs):
            write_ready.set()
            await allow_write.wait()
            await execute_ddl(*args, **kwargs)

        calendar_patches.setattr(calendar_api, "get_tenant_db", independent_sessions)
        calendar_patches.setattr(calendar_api, "_execute_ddl", pause_write)
        calendar_patches.setattr(connections, "get_tenant_db", independent_sessions)
        calendar_patches.setattr(connections, "calendar_storage_guard_db", SystemSessionLocal)
        calendar_patches.setattr(connections, "enforce_demo_source_locked", AsyncMock())
        calendar_patches.setattr(connections, "_evict_query_router_cache", AsyncMock())
        calendar_patches.setattr(authority_fence, "lock_calendar_storage", observe_lock)

        rebuild = asyncio.create_task(calendar_api.auto_create_calendar(
            ctx.project, ctx.model, ctx.source,
            calendar_api.CalendarAutoCreateRequest(
                table_name=ctx.calendar_name, calendar_type="fiscal", fiscal_year_start_month=rebuilt_start,
                start_date=date(2023, 1, 1), end_date=rebuilt_end,
            ),
            current_user=_USER,
        ))
        repoint = None
        try:
            await asyncio.wait_for(write_ready.wait(), 5)
            repoint = asyncio.create_task(connections.update_connection(
                ctx.project, reader_id, ConnectionUpdate(config={"schema": ctx.src}), current_user=admin,
            ))
            done, _ = await asyncio.wait({waiter_pid, repoint}, timeout=5, return_when=asyncio.FIRST_COMPLETED)
            assert waiter_pid in done, repoint.exception() if repoint.done() else "Repoint never reached the fence"
            await wait_for_advisory_waiter(holder.result(), repoint, waiter_pid.result())
            assert await ctx.db.scalar(select(ProjectConnection.config).where(
                ProjectConnection.id == reader_id,
            )) == {"schema": old_schema}
            allow_write.set()
            assert (await asyncio.wait_for(rebuild, 10)).fiscal_year_start_month == rebuilt_start
            if rebuilt_start == 4 and rebuilt_end == date(2025, 12, 31):
                assert (await asyncio.wait_for(repoint, 10)).config == {"schema": ctx.src}
                # Subsequent Generate still sees the route committed by the update.
                with pytest.raises(HTTPException) as refused:
                    await _generate(ctx, 7, confirm_rebuild=False)
                assert refused.value.detail["code"] == "CALENDAR_PUBLISHED_STORAGE_IN_USE"
            else:
                with pytest.raises(HTTPException) as refused:
                    await asyncio.wait_for(repoint, 10)
                assert refused.value.detail["code"] == "CALENDAR_STORAGE_INCOMPATIBLE"
                assert await ctx.db.scalar(select(ProjectConnection.config).where(
                    ProjectConnection.id == reader_id,
                )) == {"schema": old_schema}
                async with ctx.source_engine.connect() as source:
                    for table, year in ((old_table, 2025), (_q(ctx.calendar_name), 2025 if rebuilt_start == 4 else 2024)):
                        assert await source.scalar(text(
                            f"SELECT year_no FROM {table} WHERE date_key = '2025-05-01'"
                        )) == year
        finally:
            tasks = [task for task in (rebuild, repoint) if task is not None]
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.parametrize(
    "changed_key", [None, "unreadable-source", "year", "declared-week", "timestamp", "truncated", "non-fiscal-year"],
    ids=["compatible", "unreadable-source", "wrong-year", "wrong-week", "different-join-key", "truncated-range", "non-fiscal-wrong-year"],
)
async def test_connection_repoint_checks_manually_bound_fiscal_periods(calendar_run, calendar_patches, changed_key):
    from shared.db.session import SystemSessionLocal

    async with _lifecycle(calendar_run) as ctx:
        source_schema = ctx.src + "_baseline"
        async with ctx.source_engine.begin() as source:
            for name in (ctx.calendar_name, f"{source_schema}.fin_cal"):
                table = _q(name)
                await source.execute(text(f"ALTER TABLE {table} ADD fiscal_week integer"))
                await source.execute(text(f"UPDATE {table} SET fiscal_week = 1 + (business_day - DATE '2023-01-01') / 7"))
                if changed_key == "timestamp":
                    await source.execute(text(f"ALTER TABLE {table} ALTER COLUMN business_day TYPE timestamp"))
                if changed_key is None:
                    await source.execute(text(f"DELETE FROM {table} WHERE business_day = DATE '2025-05-01'"))
        bind_kwargs = (
            {"calendar_type": "standard", "fiscal_year_start_month": 1}
            if changed_key == "non-fiscal-year" else {}
        )
        bound = await _bind(
            ctx, date_column="business_day", year_column="fy_apr", month_column="per_apr", week_column="fiscal_week",
            **bind_kwargs,
        )
        assert not bound.autocreated
        snapshot = await snapshot_model(ctx.model, ctx.db)
        snapshot["calendar_tables"][0]["table_name"] = "fin_cal"
        for table in snapshot["tables"]:
            if table["physical_name"] == ctx.calendar_name:
                table["physical_name"] = "fin_cal"
        reader = await ctx.db.get(ProjectConnection, ctx.connection.id)
        reader.config = {"schema": source_schema}
        version = ModelVersion(model_id=ctx.model, version_number=1, created_by="test", snapshot_json=snapshot)
        ctx.db.add(version)
        await ctx.db.flush()
        (await ctx.db.get(Model, ctx.model)).deployed_version_id = version.id
        await ctx.db.commit()
        if changed_key == "unreadable-source":
            # The deployed connection never worked, and the new one does not have the
            # calendar yet: there are no keys to preserve, so the model can be linked.
            async with ctx.source_engine.begin() as source:
                await source.execute(text(f"DROP TABLE {_q(f'{source_schema}.fin_cal')}"))
                await source.execute(text(f"DROP TABLE {_q(ctx.calendar_name)}"))
        elif changed_key == "truncated":
            async with ctx.source_engine.begin() as source:
                await source.execute(text(
                    f"DELETE FROM {_q(ctx.calendar_name)} WHERE business_day >= DATE '2025-12-01'"
                ))
        elif changed_key:
            assignment = {
                "year": "fy_apr = fy_jul",
                "non-fiscal-year": "fy_apr = fy_jul",
                "declared-week": "fiscal_week = fiscal_week + 1",
                "timestamp": "business_day = business_day + INTERVAL '12 hours'",
            }[changed_key]
            async with ctx.source_engine.begin() as source:
                await source.execute(text(f"UPDATE {_q(ctx.calendar_name)} SET {assignment}"))
        sessions = async_sessionmaker(ctx.db.bind, expire_on_commit=False, info={"tenant_id": _USER.tenant_id})

        async def independent_sessions(_tenant_id):
            async with sessions() as db:
                yield db

        calendar_patches.setattr(connections, "get_tenant_db", independent_sessions)
        calendar_patches.setattr(connections, "calendar_storage_guard_db", SystemSessionLocal)
        calendar_patches.setattr(connections, "enforce_demo_source_locked", AsyncMock())
        calendar_patches.setattr(connections, "_evict_query_router_cache", AsyncMock())
        admin = CurrentUser(
            tenant_id=_USER.tenant_id, user_id=_USER.user_id, email="author@example.test", role="tenant_admin",
        )

        async def repoint():
            await connections.update_connection(
                ctx.project, reader.id, ConnectionUpdate(config={"schema": ctx.src}), current_user=admin,
            )

        accepted = changed_key in (None, "unreadable-source")
        if accepted:
            await repoint()
        else:
            with pytest.raises(HTTPException) as refused:
                await repoint()
            assert refused.value.detail["code"] == "CALENDAR_STORAGE_INCOMPATIBLE"
        assert await ctx.db.scalar(select(ProjectConnection.config).where(ProjectConnection.id == reader.id)) == {
            "schema": ctx.src if accepted else source_schema,
        }


@pytest.mark.parametrize(
    "changed_slot",
    ["year_no", "quarter_no", None],
    ids=["different-year", "different-quarter", "matching-values"],
)
async def test_connection_repoint_preserves_manual_standard_periods_against_generated_destination(
    calendar_run, calendar_patches, changed_slot,
):
    from shared.db.session import SystemSessionLocal

    async with _lifecycle(calendar_run) as ctx:
        source_schema = ctx.src + "_baseline"
        await _generate(ctx, 1, calendar_type="standard")
        async with ctx.source_engine.begin() as source:
            source_table = _q(f"{source_schema}.fin_cal")
            await source.execute(text(f"DROP TABLE {source_table}"))
            await source.execute(text(f"CREATE TABLE {source_table} AS TABLE {_q(ctx.calendar_name)}"))
            if changed_slot is not None:
                await source.execute(text(
                    f"UPDATE {source_table} SET {changed_slot} = {changed_slot} + 1"
                ))

        # Bind a separate model manually against the source schema so the
        # deployed snapshot has a manually bound standard calendar while the
        # destination carries verified generated storage evidence.
        reader = ProjectConnection(
            project_id=ctx.project, display_name="Manual reader", connection_type="postgresql",
            encrypted_credentials=ctx.connection.encrypted_credentials, config={"schema": source_schema},
        )
        manual_model = Model(project_id=ctx.project, slug="manual-cal", display_name="Manual", seed="test")
        ctx.db.add_all([reader, manual_model])
        await ctx.db.flush()
        manual_source = DataSource(
            model_id=manual_model.id, project_connection_id=reader.id,
            source_type="postgresql", display_name="Manual source", default_schema=source_schema, config={},
        )
        ctx.db.add(manual_source)
        await ctx.db.flush()
        manual_cal = CalendarTable(
            data_source_id=manual_source.id, table_name="fin_cal", dialect="postgresql",
            calendar_type="standard", fiscal_year_start_month=1, autocreated=False,
            date_column="date_key", year_column="year_no", quarter_column="quarter_no", month_column="month_no",
        )
        ctx.db.add(manual_cal)
        await ctx.db.flush()
        snapshot = await snapshot_model(manual_model.id, ctx.db)
        version = ModelVersion(model_id=manual_model.id, version_number=1, created_by="test", snapshot_json=snapshot)
        ctx.db.add(version)
        await ctx.db.flush()
        manual_model.deployed_version_id = version.id
        await ctx.db.commit()

        sessions = async_sessionmaker(ctx.db.bind, expire_on_commit=False, info={"tenant_id": _USER.tenant_id})

        async def independent_sessions(_tenant_id):
            async with sessions() as db:
                yield db

        calendar_patches.setattr(connections, "get_tenant_db", independent_sessions)
        calendar_patches.setattr(connections, "calendar_storage_guard_db", SystemSessionLocal)
        calendar_patches.setattr(connections, "enforce_demo_source_locked", AsyncMock())
        calendar_patches.setattr(connections, "_evict_query_router_cache", AsyncMock())
        admin = CurrentUser(
            tenant_id=_USER.tenant_id, user_id=_USER.user_id, email="author@example.test", role="tenant_admin",
        )

        async def repoint():
            await connections.update_connection(
                ctx.project, reader.id, ConnectionUpdate(config={"schema": ctx.src}), current_user=admin,
            )

        if changed_slot is None:
            await repoint()
        else:
            with pytest.raises(HTTPException) as refused:
                await repoint()
            assert refused.value.detail["code"] == "CALENDAR_STORAGE_INCOMPATIBLE"
        assert await ctx.db.scalar(select(ProjectConnection.config).where(ProjectConnection.id == reader.id)) == {
            "schema": source_schema if changed_slot else ctx.src,
        }


@pytest.mark.parametrize(
    "destination_years",
    [[2023, 2024, 2025], [2023, 2024, 2025, 2026], [2023, 2024], [2023, 2024, 2025, 2025]],
    ids=["matching", "extended", "missing-year", "duplicate-year"],
)
async def test_connection_repoint_verifies_year_only_calendar_binding(
    calendar_run, calendar_patches, destination_years,
):
    from shared.db.session import SystemSessionLocal

    async with _lifecycle(calendar_run) as ctx:
        source_schema = ctx.src + "_baseline"
        async with ctx.source_engine.begin() as source:
            for schema, years in ((source_schema, [2023, 2024, 2025]), (ctx.src, destination_years)):
                table = _q(f"{schema}.year_cal")
                await source.execute(text(f"CREATE TABLE {table} (year_no integer NOT NULL)"))
                for year in years:
                    await source.execute(text(f"INSERT INTO {table} (year_no) VALUES (:y)"), {"y": year})

        reader = ProjectConnection(
            project_id=ctx.project, display_name="Year-only reader", connection_type="postgresql",
            encrypted_credentials=ctx.connection.encrypted_credentials, config={"schema": source_schema},
        )
        year_model = Model(project_id=ctx.project, slug="year-only", display_name="Year only", seed="test")
        ctx.db.add_all([reader, year_model])
        await ctx.db.flush()
        year_source = DataSource(
            model_id=year_model.id, project_connection_id=reader.id,
            source_type="postgresql", display_name="Year source", default_schema=source_schema, config={},
        )
        ctx.db.add(year_source)
        await ctx.db.flush()
        year_cal = CalendarTable(
            data_source_id=year_source.id, table_name="year_cal", dialect="postgresql",
            calendar_type="standard", fiscal_year_start_month=1, autocreated=False,
            date_column=None, year_column="year_no",
        )
        ctx.db.add(year_cal)
        await ctx.db.flush()
        snapshot = await snapshot_model(year_model.id, ctx.db)
        version = ModelVersion(model_id=year_model.id, version_number=1, created_by="test", snapshot_json=snapshot)
        ctx.db.add(version)
        await ctx.db.flush()
        year_model.deployed_version_id = version.id
        await ctx.db.commit()

        sessions = async_sessionmaker(ctx.db.bind, expire_on_commit=False, info={"tenant_id": _USER.tenant_id})

        async def independent_sessions(_tenant_id):
            async with sessions() as db:
                yield db

        calendar_patches.setattr(connections, "get_tenant_db", independent_sessions)
        calendar_patches.setattr(connections, "calendar_storage_guard_db", SystemSessionLocal)
        calendar_patches.setattr(connections, "enforce_demo_source_locked", AsyncMock())
        calendar_patches.setattr(connections, "_evict_query_router_cache", AsyncMock())
        admin = CurrentUser(
            tenant_id=_USER.tenant_id, user_id=_USER.user_id, email="author@example.test", role="tenant_admin",
        )

        async def repoint():
            await connections.update_connection(
                ctx.project, reader.id, ConnectionUpdate(config={"schema": ctx.src}), current_user=admin,
            )

        compatible = destination_years in ([2023, 2024, 2025], [2023, 2024, 2025, 2026])
        if compatible:
            await repoint()
        else:
            with pytest.raises(HTTPException) as refused:
                await repoint()
            assert refused.value.detail["code"] == "CALENDAR_STORAGE_INCOMPATIBLE"
        assert await ctx.db.scalar(select(ProjectConnection.config).where(ProjectConnection.id == reader.id)) == {
            "schema": ctx.src if compatible else source_schema,
        }


async def _undo(ctx, generated):
    await calendar_api.undo_auto_created_calendar(
        project_id=ctx.project, model_id=ctx.model, source_id=ctx.source,
        calendar_id=generated.id,
        body=calendar_api.CalendarUndoRequest(history_provenance=generated.history_provenance["token"]),
        current_user=_USER,
    )


def _replay(generated):
    return {field: getattr(generated, field) for field in (
        "dialect", "calendar_type", "fiscal_year_start_month", "year_caption_column",
        *calendar_api._CALENDAR_COLUMN_FIELDS,
    )} | {"history_provenance": generated.history_provenance["token"]}


async def test_generate_requires_consent_before_replacing_unregistered_fact_table(calendar_run):
    """Bug-12457: the physical collision guard does not depend on a registration."""
    async with _lifecycle(calendar_run) as ctx:
        table = f"{ctx.src}.sales"
        async with ctx.source_engine.connect() as conn:
            original = (await conn.execute(text(f'SELECT to_jsonb(t) FROM {_q(table)} t'))).scalars().all()
        before = _snapshot_definition(await snapshot_model(ctx.model, ctx.db))
        body = calendar_api.CalendarAutoCreateRequest(table_name=table)
        with pytest.raises(HTTPException) as refused:
            await calendar_api.auto_create_calendar(
                project_id=ctx.project, model_id=ctx.model, source_id=ctx.source,
                body=body, current_user=_USER,
            )
        assert refused.value.status_code == 409
        assert refused.value.detail["code"] == "CALENDAR_REBUILD_CONFIRMATION_REQUIRED"
        assert refused.value.detail["table_name"] == table
        await ctx.db.rollback()
        assert _snapshot_definition(await snapshot_model(ctx.model, ctx.db)) == before
        async with ctx.source_engine.connect() as conn:
            assert (await conn.execute(text(f'SELECT to_jsonb(t) FROM {_q(table)} t'))).scalars().all() == original
        replaced = await calendar_api.auto_create_calendar(
            project_id=ctx.project, model_id=ctx.model, source_id=ctx.source,
            body=body.model_copy(update={"confirm_rebuild": True}), current_user=_USER,
        )
        assert replaced.autocreated is True
        async with ctx.source_engine.connect() as conn:
            assert (await conn.execute(text(f'SELECT COUNT(date_key) FROM {_q(table)}'))).scalar_one() > 0


@pytest.mark.parametrize("outcome", ["missing", "unavailable"])
async def test_generate_distinguishes_absent_tables_from_failed_collision_probes(calendar_run, outcome):
    """Bug-12457: only a confirmed missing table permits unconfirmed creation."""
    async with _lifecycle(calendar_run) as ctx:
        ctx.calendar_name = f"{ctx.src}.new_calendar"
        if outcome == "missing":
            created = await _generate(ctx, 4, confirm_rebuild=False)
            assert created.autocreated is True
        else:
            before = _snapshot_definition(await snapshot_model(ctx.model, ctx.db))
            with patch.object(calendar_api, "verify_source_table_exists", new=AsyncMock(
                side_effect=calendar_api.SourceProbeUnavailableError("unavailable"),
            )), pytest.raises(HTTPException) as refused:
                await _generate(ctx, 4, confirm_rebuild=True)
            assert refused.value.status_code == 503
            await ctx.db.rollback()
            assert _snapshot_definition(await snapshot_model(ctx.model, ctx.db)) == before


@pytest.mark.parametrize("confirmed", [False, True])
async def test_generate_preserves_table_created_after_absence_probe(calendar_run, confirmed):
    """An absent-table probe never authorizes dropping a concurrent creation."""
    async with _lifecycle(calendar_run) as ctx:
        ctx.calendar_name = f"{ctx.src}.concurrent_table"
        before = _snapshot_definition(await snapshot_model(ctx.model, ctx.db))
        execute_ddl = calendar_api._execute_ddl

        async def concurrent_creation(connection, ddl, db, **kwargs):
            # A separate source transaction commits after the missing-table
            # probe, immediately before Generate executes its real DDL.
            async with ctx.source_engine.begin() as conn:
                await conn.execute(text(
                    f'CREATE TABLE {_q(ctx.calendar_name)} (id int PRIMARY KEY, note text)'
                ))
                await conn.execute(text(
                    f"INSERT INTO {_q(ctx.calendar_name)} VALUES (7, 'authored data')"
                ))
            await execute_ddl(connection, ddl, db, **kwargs)

        with patch.object(calendar_api, "_execute_ddl", new=concurrent_creation), pytest.raises(HTTPException) as refused:
            await _generate(ctx, 4, confirm_rebuild=confirmed)
        assert refused.value.status_code == 502
        assert _snapshot_definition(await snapshot_model(ctx.model, ctx.db)) == before
        assert (await ctx.db.execute(select(CalendarHistoryProvenance).where(
            CalendarHistoryProvenance.model_id == ctx.model,
        ))).scalars().all() == []
        async with ctx.source_engine.connect() as conn:
            assert (await conn.execute(text(
                f'SELECT id, note FROM {_q(ctx.calendar_name)}'
            ))).all() == [(7, "authored data")]
            assert (await conn.execute(text(
                "SELECT count(*) FROM information_schema.table_constraints "
                "WHERE table_schema = :schema AND table_name = 'concurrent_table' "
                "AND constraint_type = 'PRIMARY KEY'"
            ), {"schema": ctx.src})).scalar_one() == 1


@pytest.mark.parametrize("slot,column", [("year_column", "fiscal_year"), ("year_caption_column", "fy_new")])
async def test_reconciled_direct_alias_columns_keep_canonical_deletion_cascade(tenant_schema_pool, slot, column):
    """Bug-12458: remapped period and caption columns are linked on direct aliases."""
    async with _bound_fiscal_calendar(tenant_schema_pool) as ctx:
        async def tenant(_):
            yield ctx.db
        with patch.object(tables_api, "get_tenant_db", new=tenant):
            alias = await tables_api.create_table(ctx.project, ctx.model, ctx.source,
                ModelTableCreate(table_type="calendar", physical_name="reporting.dates",
                    alias="shipping_calendar", display_name="Shipping", alias_of_table_id=ctx.spine_id),
                current_user=_USER)
        await _update(ctx, **{slot: column})
        canonical = (await ctx.db.execute(select(ModelColumn).where(
            ModelColumn.model_table_id == ctx.spine_id, ModelColumn.column_name == column,
        ))).scalar_one()
        copy = (await ctx.db.execute(select(ModelColumn).where(
            ModelColumn.model_table_id == alias.id, ModelColumn.column_name == column,
        ))).scalar_one()
        canonical_id, copy_id = canonical.id, copy.id
        assert copy.alias_of_column_id == canonical_id
        # Remove modeller bindings first; then the canonical FK must own all copies.
        await ctx.db.execute(delete(Dimension).where(Dimension.source_column_id == canonical_id))
        await ctx.db.execute(delete(ModelColumn).where(ModelColumn.id == canonical_id))
        await ctx.db.commit()
        ctx.db.expire_all()
        assert await ctx.db.get(ModelColumn, copy_id) is None


async def test_calendar_pruning_preserves_fact_group_dimension_bindings(calendar_run):
    """Bug-12459: generation ownership never authorizes cascading authored bindings."""
    async with _lifecycle(calendar_run) as ctx:
        hierarchy = await _generate_with_date_hierarchy(ctx)
        owned = [uuid.UUID(value) for value in hierarchy.date_config["generated_dimension_ids"]]
        dimension = (await ctx.db.execute(select(Dimension).where(
            Dimension.id.in_(owned), Dimension.time_grain == "half",
        ))).scalar_one()
        group = FactGroup(model_id=ctx.model, name="Sales facts", slug="sales-facts")
        conformed = ConformedDimension(project_id=ctx.project, name="Half year")
        ctx.db.add_all([group, conformed]); await ctx.db.flush()
        binding = FactGroupDimensionBinding(model_id=ctx.model, fact_group_id=group.id,
            dimension_id=dimension.id, conformed_dimension_id=conformed.id)
        ctx.db.add(binding); await ctx.db.commit()
        binding_id, dimension_id = binding.id, dimension.id
        before = _snapshot_definition(await snapshot_model(ctx.model, ctx.db))
        rows = await _calendar_rows(ctx, include_label=True)
        with pytest.raises(HTTPException) as refused:
            await _generate(ctx, 4, "retail_445")
        assert refused.value.status_code == 409
        assert "fact group bindings" in refused.value.detail
        await ctx.db.rollback(); ctx.db.expire_all()
        assert (await ctx.db.get(FactGroupDimensionBinding, binding_id)).dimension_id == dimension_id
        assert _snapshot_definition(await snapshot_model(ctx.model, ctx.db)) == before
        assert await _calendar_rows(ctx, include_label=True) == rows


@pytest.mark.parametrize("changes", [
    {"fiscal_year_start_month": 7}, {"year_caption_column": None},
    {"year_caption_column": "other_caption"}, {"month_column": None},
    {"date_column": None}, {"half_column": None},
])
async def test_calendar_redo_requires_the_complete_generated_definition(calendar_run, changes):
    """Bug-12460: no changed fiscal semantics, captions or null mappings on replay."""
    async with _lifecycle(calendar_run) as ctx:
        generated = await _generate(ctx, 4)
        replay = _replay(generated) | changes
        if changes.get("year_caption_column") == "other_caption":
            async with ctx.source_engine.begin() as conn:
                await conn.execute(text(f'ALTER TABLE {_q(ctx.calendar_name)} ADD COLUMN other_caption text'))
                await conn.execute(text(f'UPDATE {_q(ctx.calendar_name)} SET other_caption = year_label'))
        rows = await _calendar_rows(ctx, include_label=True)
        await _undo(ctx, generated)
        before = _snapshot_definition(await snapshot_model(ctx.model, ctx.db))
        with pytest.raises(HTTPException) as refused:
            await _bind(ctx, **replay)
        assert refused.value.status_code == 409
        assert "metadata mismatch" in refused.value.detail
        await ctx.db.rollback()
        assert _snapshot_definition(await snapshot_model(ctx.model, ctx.db)) == before
        assert await _calendar_rows(ctx, include_label=True) == rows


async def test_calendar_redo_rejects_mapping_added_to_a_recorded_null_slot(calendar_run):
    """Bug-12460: null in the stored definition is a value, not a wildcard."""
    async with _lifecycle(calendar_run) as ctx:
        generated = await _generate(ctx, 1, "iso_week")
        await _undo(ctx, generated)
        with pytest.raises(HTTPException) as refused:
            await _bind(ctx, **(_replay(generated) | {"month_column": "iso_week"}))
        assert refused.value.status_code == 409
        assert "metadata mismatch" in refused.value.detail
        await ctx.db.rollback()
        assert await ctx.db.get(CalendarTable, generated.id) is None


@pytest.mark.parametrize("intervening", ["mapping", "generation", "generation_undone", "attachment_failed"])
async def test_calendar_redo_preserves_intervening_calendar_changes(calendar_run, intervening):
    """Bug-12461: stale reused-registration history cannot replace a later edit."""
    async with _lifecycle(calendar_run) as ctx:
        await _generate(ctx, 4)
        generated = await _generate(ctx, 4)
        await _undo(ctx, generated)
        if intervening == "mapping":
            await calendar_api.update_calendar(**_route(ctx), calendar_id=generated.id,
                body=calendar_api.CalendarUpdateRequest(week_column=None), current_user=_USER)
        elif intervening == "attachment_failed":
            with patch.object(calendar_api, "_calendar_table_after_images", side_effect=RuntimeError("attachment failed")):
                with pytest.raises(RuntimeError, match="attachment failed"):
                    await _generate(ctx, 7)
            await ctx.db.rollback()
        else:
            later = await _generate(ctx, 4)
            if intervening == "generation_undone":
                await _undo(ctx, later)
        before = _snapshot_definition(await snapshot_model(ctx.model, ctx.db))
        rows = await _calendar_rows(ctx, include_label=True)
        with pytest.raises(HTTPException) as refused:
            await _bind(ctx, **_replay(generated))
        assert refused.value.status_code == 409
        assert "later registration edit or generation" in refused.value.detail
        await ctx.db.rollback()
        assert _snapshot_definition(await snapshot_model(ctx.model, ctx.db)) == before
        assert await _calendar_rows(ctx, include_label=True) == rows


@pytest.mark.parametrize("reused_registration", [False, True])
@pytest.mark.parametrize("field", ["alias", "display_name"])
async def test_calendar_redo_preserves_intervening_model_table_renames(
    calendar_run, reused_registration, field,
):
    """Redo protects linked tables and reused rows detached by Undo alike."""
    async with _lifecycle(calendar_run) as ctx:
        if reused_registration:
            await _generate(ctx, 4)
        else:
            ctx.db.add(ModelTable(
                model_id=ctx.model, source_id=ctx.source, table_type="dimension",
                physical_name=ctx.calendar_name, alias="original_calendar",
                display_name="Original calendar",
            ))
            await ctx.db.commit()
        generated = await calendar_api.auto_create_calendar(
            project_id=ctx.project, model_id=ctx.model, source_id=ctx.source,
            body=calendar_api.CalendarAutoCreateRequest(
                table_name=ctx.calendar_name, calendar_type="fiscal",
                fiscal_year_start_month=4, confirm_rebuild=True,
                start_date=date(2023, 1, 1), end_date=date(2025, 12, 31),
                alias="generated_calendar", display_name="Generated calendar",
            ), current_user=_USER,
        )
        table_id = (await ctx.db.execute(select(ModelTable.id).where(
            ModelTable.model_id == ctx.model,
            ModelTable.physical_name == ctx.calendar_name,
        ))).scalar_one()
        await _undo(ctx, generated)
        async def tenant(_):
            yield ctx.db
        with patch.object(tables_api, "get_tenant_db", new=tenant):
            await tables_api.update_table(
                project_id=ctx.project, model_id=ctx.model, source_id=ctx.source,
                table_id=table_id, body=ModelTableUpdate(**{field: "authored_name"}),
                current_user=_USER,
            )
        before = _snapshot_definition(await snapshot_model(ctx.model, ctx.db))
        rows = await _calendar_rows(ctx, include_label=True)
        history = (await ctx.db.execute(select(CalendarHistoryProvenance).where(
            CalendarHistoryProvenance.token == uuid.UUID(generated.history_provenance["token"]),
        ))).scalar_one()
        history_id = history.id
        recorded_state = dict(history.generated_metadata)
        with pytest.raises(HTTPException) as refused:
            await _bind(ctx, **_replay(generated),
                alias="generated_calendar", display_name="Generated calendar")
        assert refused.value.status_code == 409
        assert "refusing to overwrite" in refused.value.detail
        await ctx.db.rollback(); ctx.db.expire_all()
        assert _snapshot_definition(await snapshot_model(ctx.model, ctx.db)) == before
        assert getattr(await ctx.db.get(ModelTable, table_id), field) == "authored_name"
        assert (await ctx.db.get(CalendarHistoryProvenance, history_id)).generated_metadata == recorded_state
        assert await _calendar_rows(ctx, include_label=True) == rows


@pytest.mark.parametrize("reused", [False, True])
async def test_unchanged_calendar_history_can_redo_and_undo_again(calendar_run, reused):
    """Bug-12460/Bug-12461: strict replay retains both supported round trips."""
    async with _lifecycle(calendar_run) as ctx:
        generated = await _generate(ctx, 4)
        if reused:
            generated = await _generate(ctx, 4)
        for _ in range(2):
            await _undo(ctx, generated)
            generated = await _bind(ctx, **_replay(generated))
        await _undo(ctx, generated)


async def test_undo_refuses_while_another_project_uses_the_calendar(calendar_run):
    """Bug-19014: undo must not clear a table binding it cannot restore."""
    async with _lifecycle(calendar_run) as ctx:
        generated = await _generate(ctx, 4)
        connection_id = await ctx.db.scalar(
            select(DataSource.project_connection_id).where(DataSource.id == ctx.source)
        )
        project = Project(slug="borrower", display_name="Borrower")
        ctx.db.add(project)
        await ctx.db.flush()
        model = Model(project_id=project.id, slug="borrowing", display_name="Borrowing", seed="borrowing")
        ctx.db.add(model)
        await ctx.db.flush()
        await acquire_model_definition_lock(ctx.db, model.id)
        source = DataSource(
            model_id=model.id, project_connection_id=connection_id, source_type="postgresql",
            display_name="Imported", config={},
        )
        ctx.db.add(source)
        await ctx.db.flush()
        borrowed = ModelTable(
            model_id=model.id, source_id=source.id, table_type="calendar", physical_name=ctx.calendar_name,
            alias="borrowed_dates", display_name="Borrowed dates", calendar_table_id=generated.id,
        )
        ctx.db.add(borrowed)
        await ctx.db.commit()

        with pytest.raises(HTTPException) as undo:
            await _undo(ctx, generated)
        with pytest.raises(HTTPException) as unregister:
            await calendar_api.delete_calendar(
                project_id=ctx.project, model_id=ctx.model, source_id=ctx.source,
                calendar_id=generated.id, current_user=_USER, recoverable=True,
            )
        for refused in (undo, unregister):
            assert refused.value.status_code == 409
            assert "orrowed" not in str(refused.value.detail) and "orrower" not in str(refused.value.detail)
        await ctx.db.refresh(borrowed)
        assert borrowed.calendar_table_id == generated.id

        await acquire_model_definition_lock(ctx.db, model.id)
        await ctx.db.delete(borrowed)
        await ctx.db.commit()
        await _undo(ctx, generated)
        assert await ctx.db.get(CalendarTable, generated.id) is None


@pytest.mark.parametrize("dependency", ["default filter", "grain"])
async def test_calendar_undo_preserves_dimensions_with_dependents(calendar_run, dependency):
    async with _lifecycle(calendar_run) as ctx:
        generated = await _generate(ctx, 4)
        provenance = (await ctx.db.execute(select(CalendarHistoryProvenance).where(
            CalendarHistoryProvenance.token == uuid.UUID(generated.history_provenance["token"]),
        ))).scalar_one()
        source_column_id = (await ctx.db.execute(select(ModelColumn.id).where(
            ModelColumn.model_table_id == ctx.fact_id, ModelColumn.column_name == "sale_date",
        ))).scalar_one()
        dimension = Dimension(
            model_id=ctx.model, name="order_day", source_column_id=source_column_id,
            is_time_dim=True, time_grain="day",
        )
        ctx.db.add(dimension)
        await ctx.db.flush()
        # Provisioning history can own dimensions from a generated date hierarchy.
        provenance.generated_metadata = {
            **provenance.generated_metadata, "generated_dimension_ids": [str(dimension.id)],
        }
        provenance_id = provenance.id
        if dependency == "default filter":
            ctx.db.add(Persona(
                model_id=ctx.model, name="First day", slug="first_day",
                audience_roles=["viewer"], default_filters={str(dimension.id): "2024-01-01"},
            ))
        else:
            source = await ctx.db.get(DataSource, ctx.source)
            target = DataTarget(
                model_id=ctx.model, project_connection_id=source.project_connection_id,
                target_type="postgresql", display_name="Target",
            )
            ctx.db.add(target)
            await ctx.db.flush()
            ctx.db.add(AggregateDefinition(
                model_id=ctx.model, target_id=target.id, physical_table_name="daily_summary",
                status="fresh", grain=[dimension.name],
            ))
        await ctx.db.commit()
        before = _snapshot_definition(await snapshot_model(ctx.model, ctx.db, include_aggregates=True))
        with pytest.raises(HTTPException) as refused:
            await _undo(ctx, generated)
        assert refused.value.status_code == 409
        assert "order_day" in refused.value.detail and dependency in refused.value.detail
        assert _snapshot_definition(await snapshot_model(ctx.model, ctx.db, include_aggregates=True)) == before
        assert (await ctx.db.get(CalendarHistoryProvenance, provenance_id)).calendar_id == generated.id


@pytest.mark.parametrize("binding", [
    "dimension", "measure", "calculation", "resolved_date", "missing_lineage", "partial_lineage",
])
async def test_delete_generated_hierarchy_preserves_calendar_alias_used_by_bound_field(calendar_run, binding):
    async with _lifecycle(calendar_run) as ctx:
        # A date-only spine produces an alias with generated calculated levels.
        await acquire_model_definition_lock(ctx.db, ctx.model)
        spine = ModelTable(
            model_id=ctx.model, source_id=ctx.source, physical_name=ctx.calendar_name,
            alias="calendar", display_name="Calendar", table_type="calendar",
        )
        ctx.db.add(spine)
        await ctx.db.flush()
        ctx.db.add(ModelColumn(model_table_id=spine.id, column_name="business_day", data_type="date"))
        fact_column_id = (await ctx.db.execute(select(ModelColumn.id).where(
            ModelColumn.model_table_id == ctx.fact_id, ModelColumn.column_name == "sale_date",
        ))).scalar_one()
        await hierarchies_api.batch_create_date_hierarchies(
            project_id=ctx.project, model_id=ctx.model, current_user=_USER,
            body=HierarchyBatchDateRequest(calendar_table_id=spine.id, column_ids=[fact_column_id], grain="y_m_d"),
        )
        await acquire_model_definition_lock(ctx.db, ctx.model)
        hierarchy_id = (await ctx.db.execute(select(HierarchyDefinition.id).where(
            HierarchyDefinition.model_id == ctx.model,
        ))).scalar_one()
        join_id, alias_id, column_id = (await ctx.db.execute(select(
            Join.id, Join.right_table_id, Join.right_column_id,
        ).join(ModelTable, ModelTable.id == Join.right_table_id).where(
            Join.left_table_id == ctx.fact_id, ModelTable.table_type == "dim_detail",
        ))).one()
        if binding == "dimension":
            field = Dimension(id=uuid.uuid4(), model_id=ctx.model, name="calendar_day", source_column_id=column_id)
            persona = Persona(
                model_id=ctx.model, name="First day", slug="first_day", audience_roles=["viewer"],
                default_filters={str(field.id): "2024-01-01"},
            )
            aggregate = AggregateDefinition(
                model_id=ctx.model, target_id=ctx.target, physical_table_name="daily_summary",
                status="fresh", grain=[field.name],
            )
            ctx.db.add_all([persona, aggregate])
        elif binding == "measure":
            field = Measure(
                model_id=ctx.model, name="calendar_day_count", source_column_id=column_id,
                data_type="date", default_agg="count",
            )
        elif binding in {"calculation", "missing_lineage", "partial_lineage"}:
            alias = await ctx.db.get(ModelTable, alias_id)
            lineage = {
                "calculation": [str(alias_id)],
                "missing_lineage": None,
                "partial_lineage": [str(ctx.fact_id)],
            }[binding]
            field = Dimension(
                model_id=ctx.model, name="calendar_year",
                calc_expression=f'EXTRACT(YEAR FROM {_q(alias.alias)}."business_day")',
                calc_expression_tables=lineage,
            )
            if binding != "calculation":
                # Legacy filters can resolve through a join already in the query.
                (await ctx.db.get(Join, join_id)).population_participation = "population_defining"
                field.name = "calendar_day_caption"
                field.calc_expression = f'CAST({_q(alias.alias)}."business_day" AS TEXT)'
                amount_column_id = (await ctx.db.execute(select(ModelColumn.id).where(
                    ModelColumn.model_table_id == ctx.fact_id, ModelColumn.column_name == "amount",
                ))).scalar_one()
                sale_day = Dimension(model_id=ctx.model, name="sale_day", source_column_id=fact_column_id)
                amount = Measure(
                    model_id=ctx.model, name="sales_amount", source_column_id=amount_column_id, default_agg="sum",
                )
                ctx.db.add_all([sale_day, amount])
                await ctx.db.flush()
                persona = Persona(
                    model_id=ctx.model, name="First day", slug="first_day", audience_roles=["viewer"],
                    included_dimension_ids=[str(sale_day.id)],
                    default_filters={str(sale_day.id): "2024-01-01"},
                )
                ctx.db.add(persona)
        else:
            amount_column_id = (await ctx.db.execute(select(ModelColumn.id).where(
                ModelColumn.model_table_id == ctx.fact_id, ModelColumn.column_name == "amount",
            ))).scalar_one()
            field = Measure(
                model_id=ctx.model, name="sales_by_calendar", source_column_id=amount_column_id,
                resolved_date_col_id=column_id, default_agg="sum",
            )
        ctx.db.add(field)
        await ctx.db.flush()
        field_id = field.id
        if binding == "dimension":
            persona_id, aggregate_id = persona.id, aggregate.id
        if binding in {"missing_lineage", "partial_lineage"}:
            persona_id = persona.id
        await ctx.db.commit()

        await hierarchies_api.delete_hierarchy(
            project_id=ctx.project, model_id=ctx.model, hierarchy_id=hierarchy_id, current_user=_USER,
        )

        ctx.db.expire_all()
        assert await ctx.db.get(HierarchyDefinition, hierarchy_id) is None
        stored_field = await ctx.db.get(type(field), field_id)
        if binding in {"missing_lineage", "partial_lineage"}:
            model = await ctx.db.get(Model, ctx.model)
            rows = await _deployed_model_rows(ctx, {
                "sql": f'SELECT sale_day, SUM(sales_amount) FROM "{model.slug}" GROUP BY sale_day',
                "persona_id": str(persona_id),
            })
            assert rows == {date(2024, 1, 1): 34}
        if binding in {"calculation", "missing_lineage", "partial_lineage"}:
            assert stored_field.calc_expression_tables == lineage
        elif binding == "resolved_date":
            assert stored_field.resolved_date_col_id == column_id
        else:
            assert stored_field.source_column_id == column_id
        assert (await ctx.db.get(ModelColumn, column_id)).model_table_id == alias_id
        assert (await ctx.db.get(Join, join_id)).right_column_id == column_id
        if binding == "dimension":
            assert (await ctx.db.get(Persona, persona_id)).default_filters == {str(field.id): "2024-01-01"}
            stored_aggregate = await ctx.db.get(AggregateDefinition, aggregate_id)
            assert stored_aggregate.grain == ["calendar_day"]
            assert stored_aggregate.status == "fresh"
        if binding in {"calculation", "resolved_date"}:
            join = await ctx.db.get(Join, join_id)
            fact_date = await ctx.db.get(ModelColumn, join.left_column_id)
            alias = await ctx.db.get(ModelTable, alias_id)
            alias_date = await ctx.db.get(ModelColumn, join.right_column_id)
            from_clause = (
                f'FROM {_q(ctx.src + ".sales")} AS f '
                f'JOIN {_q(alias.physical_name)} AS {_q(alias.alias)} '
                f'ON f.{_q(fact_date.column_name)} = {_q(alias.alias)}.{_q(alias_date.column_name)}'
            )
            if binding == "calculation":
                assert await _source_rows(ctx, (
                    f"SELECT {stored_field.calc_expression}, COUNT(*) {from_clause} GROUP BY 1"
                )) == {2023: 12, 2024: 12, 2025: 12}
            else:
                resolved_date = await ctx.db.get(ModelColumn, stored_field.resolved_date_col_id)
                amount = await ctx.db.get(ModelColumn, stored_field.source_column_id)
                assert await _source_rows(ctx, (
                    f'SELECT EXTRACT(YEAR FROM {_q(alias.alias)}.{_q(resolved_date.column_name)}), '
                    f'SUM(f.{_q(amount.column_name)}) {from_clause} GROUP BY 1'
                )) == {2023: 1056, 2024: 1068, 2025: 1080}


@pytest.mark.parametrize("reused_registration", [False, True])
async def test_calendar_redo_preserves_two_table_rename_swap(calendar_run, reused_registration):
    """Bug-12608: unchanged name sets cannot conceal edits to surviving tables."""
    async with _lifecycle(calendar_run) as ctx:
        if reused_registration:
            original = await _generate(ctx, 4)
            ctx.db.add(ModelTable(
                model_id=ctx.model, source_id=ctx.source, table_type="calendar",
                physical_name=ctx.calendar_name, calendar_table_id=original.id,
                alias="second_calendar", display_name="Second calendar",
            ))
        else:
            ctx.db.add_all([
                ModelTable(
                    model_id=ctx.model, source_id=ctx.source, table_type="dimension",
                    physical_name=ctx.calendar_name, alias=alias, display_name=caption,
                )
                for alias, caption in (
                    ("original_calendar", "Original calendar"),
                    ("second_calendar", "Second calendar"),
                )
            ])
        await ctx.db.commit()
        generated = await calendar_api.auto_create_calendar(
            project_id=ctx.project, model_id=ctx.model, source_id=ctx.source,
            body=calendar_api.CalendarAutoCreateRequest(
                table_name=ctx.calendar_name, calendar_type="fiscal",
                fiscal_year_start_month=4, confirm_rebuild=True,
                start_date=date(2023, 1, 1), end_date=date(2025, 12, 31),
                alias="generated_calendar", display_name="Generated calendar",
            ), current_user=_USER,
        )
        await _undo(ctx, generated)
        tables = (await ctx.db.execute(select(ModelTable).where(
            ModelTable.model_id == ctx.model, ModelTable.source_id == ctx.source,
            ModelTable.physical_name == ctx.calendar_name,
        ).order_by(ModelTable.id))).scalars().all()
        assert len(tables) == 2
        first_id, second_id = (table.id for table in tables)
        first_name, second_name = (
            {"alias": table.alias, "display_name": table.display_name} for table in tables
        )

        async def tenant(_):
            yield ctx.db

        with patch.object(tables_api, "get_tenant_db", new=tenant):
            for table_id, changes in (
                (first_id, {"alias": "swap_in_progress"}),
                (second_id, first_name), (first_id, second_name),
            ):
                await tables_api.update_table(
                    project_id=ctx.project, model_id=ctx.model, source_id=ctx.source,
                    table_id=table_id, body=ModelTableUpdate(**changes),
                    current_user=_USER,
                )
        before = _snapshot_definition(await snapshot_model(ctx.model, ctx.db))
        rows = await _calendar_rows(ctx, include_label=True)
        history = (await ctx.db.execute(select(CalendarHistoryProvenance).where(
            CalendarHistoryProvenance.token == uuid.UUID(generated.history_provenance["token"]),
        ))).scalar_one()
        history_id, recorded = history.id, dict(history.generated_metadata)
        with pytest.raises(HTTPException) as refused:
            await _bind(ctx, **_replay(generated),
                alias="generated_calendar", display_name="Generated calendar")
        assert refused.value.status_code == 409
        assert "refusing to overwrite" in refused.value.detail
        assert _snapshot_definition(await snapshot_model(ctx.model, ctx.db)) == before
        await ctx.db.rollback(); ctx.db.expire_all()
        for table_id, expected in ((first_id, second_name), (second_id, first_name)):
            table = await ctx.db.get(ModelTable, table_id)
            assert {field: getattr(table, field) for field in expected} == expected
        history = await ctx.db.get(CalendarHistoryProvenance, history_id)
        assert history.calendar_id is None
        assert history.generated_metadata == recorded
        assert await _calendar_rows(ctx, include_label=True) == rows


@pytest.mark.parametrize("state_format", ["versioned", "ordinal", "unversioned"])
async def test_calendar_history_stack_can_redo_after_original_registration_removal(calendar_run, state_format):
    """Bug-12461/Bug-12608: history-owned ID regeneration permits stack replay."""
    async with _lifecycle(calendar_run) as ctx:
        first = await _generate(ctx, 4)
        second = await _generate(ctx, 4)
        for _ in range(2):
            previous_table_id = (await ctx.db.execute(select(ModelTable.id).where(
                ModelTable.model_id == ctx.model, ModelTable.calendar_table_id == first.id,
            ))).scalar_one()
            await _undo(ctx, second)
            if state_format != "versioned":
                history = (await ctx.db.execute(select(CalendarHistoryProvenance).where(
                    CalendarHistoryProvenance.token == uuid.UUID(second.history_provenance["token"]),
                ))).scalar_one()
                metadata = dict(history.generated_metadata)
                state = dict(metadata["redo_state"])
                state.pop("schema_version", None)
                state["model_tables"] = [
                    {**row, "id": row["id"].removesuffix(":calendar") + ":0"}
                    if state_format == "ordinal" and row["id"].startswith("history:") else row for row in state["model_tables"]
                ]
                history.generated_metadata = {**metadata, "redo_state": state}
                await ctx.db.commit()
            await _undo(ctx, first)
            first = await _bind(ctx, **_replay(first))
            replayed_table_id = (await ctx.db.execute(select(ModelTable.id).where(
                ModelTable.model_id == ctx.model, ModelTable.calendar_table_id == first.id,
            ))).scalar_one()
            assert replayed_table_id != previous_table_id
            second = await _bind(ctx, **_replay(second))
            assert first.id == second.id


@pytest.mark.parametrize("colliding_names", [False, True])
async def test_companion_history_replays_with_reversed_hierarchy_order(calendar_run, colliding_names):
    """Replaying an earlier generation keeps each source-date companion's identity."""
    from src.api import hierarchies as hierarchies_api

    async with _lifecycle(calendar_run) as ctx:
        calendar = await _generate(ctx, 4)
        if colliding_names:
            async with ctx.source_engine.begin() as connection:
                await connection.execute(text(f'CREATE TABLE "{ctx.src}".shipments (sale_date date)'))
                await connection.execute(text(f'INSERT INTO "{ctx.src}".shipments SELECT sale_date FROM "{ctx.src}".sales'))
            ship_table = ModelTable(model_id=ctx.model, source_id=ctx.source, table_type="fact",
                                    physical_name=f"{ctx.src}.shipments", alias="shipments", display_name="Shipments")
            ctx.db.add(ship_table)
            await ctx.db.flush()
            ship_date = ModelColumn(model_table_id=ship_table.id, column_name="sale_date", data_type="date")
        else:
            async with ctx.source_engine.begin() as connection:
                await connection.execute(text(f'ALTER TABLE "{ctx.src}".sales ADD COLUMN ship_date date'))
            ship_date = ModelColumn(model_table_id=ctx.fact_id, column_name="ship_date", data_type="date")
        ctx.db.add(ship_date)
        await ctx.db.flush()
        sale_date = (await ctx.db.execute(select(ModelColumn).where(
            ModelColumn.model_table_id == ctx.fact_id, ModelColumn.column_name == "sale_date",
        ))).scalar_one()
        # Supported expression-backed generated hierarchies are upgraded to
        # physical companions by Generate, one per source-date role.
        for name, column in [("Order", sale_date), ("Ship", ship_date)]:
            year = UserDefinedAttribute(
                model_id=ctx.model, table_id=column.model_table_id, name=f"{name}_year",
                expression=f'EXTRACT(YEAR FROM "{column.column_name}")',
                output_data_type="integer", validated=True,
            )
            ctx.db.add(year)
            await ctx.db.flush()
            hierarchy = HierarchyDefinition(
                model_id=ctx.model, name=name, type="date_embedded",
                dimension_kind="time", calendar_type="fiscal",
            )
            ctx.db.add(hierarchy)
            await ctx.db.flush()
            level = HierarchyLevel(
                hierarchy_id=hierarchy.id, name="Year", ordinal=0, time_unit="year",
                key_attribute_id=year.id, key_attribute_source="user_defined_attribute",
            )
            ctx.db.add(level)
            await ctx.db.flush()
            hierarchy.date_config = {
                "calendar_table_id": str(calendar.id), "source_attribute_id": str(column.id),
                "generated_level_keys": [hierarchies_api._calendar_level_key(level)],
            }
        await ctx.db.commit()

        execute = ctx.db.execute
        reverse = False

        async def ordered_execute(statement, *args, **kwargs):
            descriptions = getattr(statement, "column_descriptions", [])
            if len(descriptions) == 1 and descriptions[0].get("expr") is HierarchyDefinition:
                statement = statement.order_by(None).order_by(
                    HierarchyDefinition.name.desc() if reverse else HierarchyDefinition.name.asc(),
                )
            return await execute(statement, *args, **kwargs)

        async def companion_ids(generated):
            history = (await ctx.db.execute(select(CalendarHistoryProvenance).where(
                CalendarHistoryProvenance.token == uuid.UUID(generated.history_provenance["token"]),
            ))).scalar_one()
            return list(history.generated_metadata["generated_model_table_ids"])

        # Only database enumeration order changes; reconciliation, ownership,
        # Undo and Bind all execute their real production implementations.
        with patch.object(ctx.db, "execute", new=ordered_execute):
            first = await _generate(ctx, 4, confirm_rebuild=True)
            second = await _generate(ctx, 4, confirm_rebuild=True)
            original_ids = await companion_ids(first)
            assert len(original_ids) == 2
            original_names = ["Order Calendar", "Ship Calendar"]
            for _ in range(2):
                await _undo(ctx, second)
                await _undo(ctx, first)
                reverse = not reverse
                first = await _bind(ctx, **_replay(first))
                replayed_ids = await companion_ids(first)
                assert len(replayed_ids) == 2
                assert set(replayed_ids).isdisjoint(original_ids)
                second = await _bind(ctx, **_replay(second))
                assert first.id == second.id
                companions = (await ctx.db.execute(select(ModelTable).where(
                    ModelTable.id.in_([uuid.UUID(value) for value in replayed_ids]),
                ))).scalars().all()
                names = {str(table.id): table.display_name for table in companions}
                replayed_names = [names[value] for value in replayed_ids]
                assert replayed_names == list(reversed(original_names))
                original_ids, original_names = replayed_ids, replayed_names


@pytest.mark.parametrize("table_created", [False, True])
@pytest.mark.parametrize("edit", [{"is_hidden": True}, {"data_type": "varchar(64)"},
    {"display_name": "My caption"}, {"description": "Authored"}, None])
async def test_calendar_undo_preserves_customized_created_columns(calendar_run, edit, table_created):
    """Bug-12462: only an unchanged complete creation image authorizes removal."""
    async with _lifecycle(calendar_run) as ctx:
        generated = await _generate(ctx, 4)
        spine_id = (await ctx.db.execute(select(ModelTable.id).where(
            ModelTable.model_id == ctx.model, ModelTable.table_type == "calendar",
        ))).scalar_one()
        if not table_created:
            await ctx.db.execute(delete(ModelColumn).where(
                ModelColumn.model_table_id == spine_id, ModelColumn.column_name == "year_label",
            )); await ctx.db.commit()
            generated = await _generate(ctx, 4)
        column = (await ctx.db.execute(select(ModelColumn).where(
            ModelColumn.model_table_id == spine_id, ModelColumn.column_name == "year_label",
        ))).scalar_one()
        column_id = column.id
        if edit is None:
            await _undo(ctx, generated)
            ctx.db.expire_all()
            assert await ctx.db.get(ModelColumn, column_id) is None
        else:
            assert any(getattr(column, key) != value for key, value in edit.items()), "The fixture must make a real authored edit"
            for key, value in edit.items():
                setattr(column, key, value)
            await ctx.db.commit()
            before = _snapshot_definition(await snapshot_model(ctx.model, ctx.db))
            with pytest.raises(HTTPException) as refused:
                await _undo(ctx, generated)
            assert refused.value.status_code == 409
            assert "later generated column edit" in refused.value.detail
            await ctx.db.rollback(); ctx.db.expire_all()
            assert _snapshot_definition(await snapshot_model(ctx.model, ctx.db)) == before
            column = await ctx.db.get(ModelColumn, column_id)
            assert all(getattr(column, key) == value for key, value in edit.items())


async def test_coverage_uses_the_selected_occurrence_and_integer_fact_dates(calendar_run):
    """Coverage matches every non-null key on the selected column (Bug-14688, Bug-14687, Bug-17985)."""
    async with _lifecycle(calendar_run) as ctx:
        calendar = await _bind(ctx, date_column="business_day", year_column="fy_apr")
        async with ctx.source_engine.begin() as conn:
            await conn.execute(text(
                f'ALTER TABLE "{ctx.src}".sales ADD COLUMN date_id integer'
            ))
            await conn.execute(text(
                f"""UPDATE "{ctx.src}".sales SET date_id = to_char(sale_date, 'YYYYMMDD')::integer
                    WHERE sale_date <> DATE '2024-03-01'"""
            ))
        fact = await ctx.db.get(ModelTable, ctx.fact_id)
        archive = ModelTable(
            model_id=ctx.model, source_id=ctx.source, table_type="fact",
            physical_name="archive.sales", alias="archived_sales", display_name="Archived sales",
        )
        ctx.db.add(archive)
        await ctx.db.flush()
        current_key = ModelColumn(model_table_id=fact.id, column_name="date_id", data_type="integer")
        archive_key = ModelColumn(model_table_id=archive.id, column_name="date_id", data_type="integer")
        ctx.db.add_all([current_key, archive_key])
        await ctx.db.commit()

        async def check(table_id, column_id):
            return await calendar_api.check_calendar_coverage(
                **_route(ctx), calendar_id=calendar.id, fact_table_id=table_id,
                fact_date_column_id=column_id, current_user=_USER,
            )

        result = await check(fact.id, current_key.id)
        assert result.covered is True
        assert (result.fact_min, result.fact_max) == ("2023-01-01", "2025-12-01")
        assert result.calendar_date_count == 1066

        set_interior_key = text(
            f"""UPDATE "{ctx.src}".sales SET date_id = :key WHERE sale_date = DATE '2024-02-01'"""
        )
        async with ctx.source_engine.begin() as conn:
            await conn.execute(set_interior_key, {"key": 20240230})
        unmatched = await check(fact.id, current_key.id)
        assert unmatched.covered is False
        assert "fact keys have no matching calendar date" in unmatched.warning
        assert (unmatched.fact_min, unmatched.fact_max) == (result.fact_min, result.fact_max)
        assert unmatched.calendar_date_count == result.calendar_date_count

        async with ctx.source_engine.begin() as conn:
            await conn.execute(set_interior_key, {"key": 20240201})
        assert (await check(fact.id, current_key.id)).covered is True

        async with ctx.source_engine.begin() as conn:
            await conn.execute(text(f"DELETE FROM {_q(calendar.table_name)} WHERE business_day = DATE '2024-02-29'"))
        result = await check(fact.id, current_key.id)
        assert result.covered is False
        assert result.gap == "interior"
        assert result.calendar_date_count == 1065

        with pytest.raises(HTTPException) as wrong_table:
            await check(archive.id, current_key.id)
        assert wrong_table.value.status_code == 422

        async with ctx.source_engine.begin() as conn:
            await conn.execute(text(
                f'UPDATE "{ctx.src}".sales SET date_id = 20251301 WHERE sale_date = DATE \'2025-12-01\''
            ))
        result = await check(fact.id, current_key.id)
        assert result.covered is None
        assert "invalid date boundary" in result.warning


async def test_unregister_refuses_model_dependencies_and_preserves_source_and_table(calendar_run):
    """Only an unused calendar can be unregistered (Bug-7209, Bug-14521, Bug-14698)."""
    async with _lifecycle(calendar_run) as ctx:
        calendar = await _bind(
            ctx, calendar_type="standard", fiscal_year_start_month=1,
            date_column="business_day", year_column="fy_apr",
            alias="reporting_dates", display_name="Reporting dates",
        )
        table = await ctx.db.scalar(select(ModelTable).where(ModelTable.calendar_table_id == calendar.id))
        fact_date = await ctx.db.scalar(select(ModelColumn).where(
            ModelColumn.model_table_id == ctx.fact_id, ModelColumn.column_name == "sale_date",
        ))
        expression_hierarchy = HierarchyDefinition(
            model_id=ctx.model, name="Order periods", type="date_embedded", dimension_kind="time",
            calendar_type="standard",
            date_config={
                "calendar_table_id": str(calendar.id),
                "source_attribute_id": str(fact_date.id),
                "source_attribute_source": "physical_column",
            },
        )
        ctx.db.add(expression_hierarchy)
        await ctx.db.commit()

        async def unregister():
            return await calendar_api.delete_calendar(
                project_id=ctx.project, model_id=ctx.model, source_id=ctx.source,
                calendar_id=calendar.id, current_user=_USER, recoverable=True,
            )

        with pytest.raises(HTTPException) as hierarchy_dependency:
            await unregister()
        assert hierarchy_dependency.value.status_code == 409
        assert "Order periods" in hierarchy_dependency.value.detail
        await ctx.db.delete(expression_hierarchy)
        await ctx.db.commit()

        changes = await calendar_api.associate_calendar(
            project_id=ctx.project, model_id=ctx.model, source_id=ctx.source,
            calendar_id=calendar.id, current_user=_USER,
            body=calendar_api.CalendarAssociationRequest(source_column_id=fact_date.id),
        )
        with pytest.raises(HTTPException) as join_dependency:
            await unregister()
        assert join_dependency.value.status_code == 409
        assert await ctx.db.get(Join, changes.join_id) is not None
        await calendar_api.undo_calendar_association(
            project_id=ctx.project, model_id=ctx.model, source_id=ctx.source,
            calendar_id=calendar.id, current_user=_USER, join_id=changes.join_id,
            source_column_id=fact_date.id, created_alias_id=None,
        )

        alias = await tables_api.create_model_table(
            ctx.db, project_id=ctx.project, model_id=ctx.model, source_id=ctx.source,
            body=ModelTableCreate(
                physical_name=table.physical_name, table_type="calendar", alias_of_table_id=table.id,
                alias="additional_dates", display_name="Additional dates",
            ),
        )
        await ctx.db.commit()
        with pytest.raises(HTTPException) as alias_dependency:
            await unregister()
        assert alias_dependency.value.status_code == 409
        assert "additional_dates" in alias_dependency.value.detail
        await ctx.db.delete(alias)
        await ctx.db.commit()

        deletion = await unregister()
        assert await ctx.db.get(CalendarTable, calendar.id) is None
        await ctx.db.refresh(table)
        assert (table.table_type, table.calendar_table_id, table.alias, table.display_name) == (
            "dim_detail", None, "reporting_dates", "Reporting dates",
        )
        async with ctx.source_engine.connect() as conn:
            assert (await conn.scalar(text(f'SELECT COUNT(*) FROM {_q(calendar.table_name)}'))) == 1096

        async def restore():
            return await calendar_api.restore_deleted_calendar(
                project_id=ctx.project, model_id=ctx.model, source_id=ctx.source, current_user=_USER,
                body=calendar_api.CalendarRecovery(**json.loads(deletion.body)),
            )

        table.display_name = "Later edit"
        await ctx.db.commit()
        with pytest.raises(HTTPException) as newer_edit:
            await restore()
        assert newer_edit.value.status_code == 409
        await ctx.db.refresh(table)
        assert table.display_name == "Later edit"
        assert await ctx.db.get(CalendarTable, calendar.id) is None

        table.display_name = "Reporting dates"
        await ctx.db.commit()
        restored = await restore()
        await ctx.db.refresh(table)
        assert (table.calendar_table_id, table.alias, table.display_name) == (
            calendar.id, "reporting_dates", "Reporting dates",
        )
        assert restored.id == calendar.id


async def test_restore_preserves_july_calendar_and_earlier_generate_history(calendar_run):
    """Restoring a removed calendar preserves its fiscal month and registration identity (Bug-14525)."""
    async with _lifecycle(calendar_run) as ctx:
        calendar = await _generate(ctx, 7)
        scope = dict(project_id=ctx.project, model_id=ctx.model, source_id=ctx.source, current_user=_USER)
        deleted = await calendar_api.delete_calendar(**scope, calendar_id=calendar.id, recoverable=True)
        recovery = calendar_api.CalendarRecovery(**json.loads(deleted.body))
        other_modeller = CurrentUser(
            tenant_id=_USER.tenant_id, user_id="other@test", email="other@test", role="admin",
        )
        with pytest.raises(HTTPException) as wrong_user:
            await calendar_api.restore_deleted_calendar(
                **{**scope, "current_user": other_modeller}, body=recovery,
            )
        assert wrong_user.value.status_code == 404
        restored = await calendar_api.restore_deleted_calendar(**scope, body=recovery)
        assert restored.id == calendar.id
        assert restored.autocreated is True
        assert restored.fiscal_year_start_month == 7
        with pytest.raises(HTTPException) as used_token:
            await calendar_api.restore_deleted_calendar(**scope, body=recovery)
        assert used_token.value.status_code == 404

        await calendar_api.undo_auto_created_calendar(
            **scope, calendar_id=calendar.id,
            body=calendar_api.CalendarUndoRequest(history_provenance=calendar.history_provenance["token"]),
        )
        assert await ctx.db.get(CalendarTable, calendar.id) is None
