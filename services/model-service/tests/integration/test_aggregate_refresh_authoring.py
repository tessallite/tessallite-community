"""Aggregate creation and incremental scheduling through the model-service owners."""
from __future__ import annotations

import os
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from shared.db.models import (
    AggregateRefreshPolicy,
    DataSource,
    DataTarget,
    Dimension,
    Model,
    ModelColumn,
    ModelTable,
    Project,
    ProjectConnection,
)
from shared.schemas.pydantic_models import AggregateDefinitionCreate, RefreshPolicyCreate
from src.api import aggregates, refresh


@pytest.mark.integration
@pytest.mark.asyncio
async def test_default_schedule_and_incremental_preconditions(tenant_schema_pool, monkeypatch):
    url = os.environ.get("TESSALLITE_VERSIONING_DB_URL")
    if not url:
        pytest.skip("requires disposable PostgreSQL")
    async with tenant_schema_pool.schema(url) as schema:
        engine = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with sessions() as db:
                project = Project(slug="orders", display_name="Orders")
                db.add(project)
                await db.flush()
                model = Model(project_id=project.id, slug="orders", display_name="Orders", seed=uuid4().hex)
                connection = ProjectConnection(
                    project_id=project.id, display_name="Orders", connection_type="postgresql",
                    encrypted_credentials=b"unused",
                )
                separate = ProjectConnection(
                    project_id=project.id, display_name="Separate", connection_type="postgresql",
                    encrypted_credentials=b"unused",
                )
                db.add_all([model, connection, separate])
                await db.flush()
                source = DataSource(
                    model_id=model.id, project_connection_id=connection.id,
                    source_type="postgresql", display_name="Orders",
                )
                target = DataTarget(
                    model_id=model.id, project_connection_id=connection.id,
                    target_type="postgresql", display_name="Summaries",
                )
                db.add_all([source, target])
                await db.flush()
                table = ModelTable(
                    model_id=model.id, source_id=source.id, table_type="fact",
                    physical_name="orders", alias="orders", display_name="Orders",
                )
                db.add(table)
                await db.flush()
                timestamp, date, other = [
                    ModelColumn(model_table_id=table.id, column_name=name, data_type=data_type)
                    for name, data_type in [
                        ("logged_at", "timestamp with time zone"),
                        ("event_date", "date"),
                        ("loaded_at", "timestamptz"),
                    ]
                ]
                db.add_all([timestamp, date, other])
                await db.flush()
                db.add_all([
                    Dimension(model_id=model.id, name="event_time", source_column_id=timestamp.id),
                    Dimension(model_id=model.id, name="event_day", source_column_id=date.id),
                ])
                await db.commit()

            async def tenant_db(_tenant_id):
                async with sessions() as db:
                    yield db

            async def default_setting(key, **_scope):
                assert key == "aggregate.default_cron"
                return "0 3 * * *"

            monkeypatch.setattr(aggregates, "get_tenant_db", tenant_db)
            monkeypatch.setattr(refresh, "get_tenant_db", tenant_db)
            monkeypatch.setattr(aggregates, "get_setting", default_setting)
            user = SimpleNamespace(tenant_id="tenant", email="modeller@example.test")
            created = await aggregates.create_aggregate(
                project.id, model.id,
                AggregateDefinitionCreate(
                    target_id=target.id, grain=["event_time", "event_day"], confirm_redundant_grain=True,
                ),
                user,
            )
            scope = (project.id, model.id, created.id)
            default = await refresh.get_refresh_policy(*scope, user)
            assert (default.refresh_mode, default.cron_expression) == ("scheduled", "0 3 * * *")

            choices = await refresh.get_incremental_options(*scope, user)
            assert [(column.id, column.label) for column in choices.columns] == [
                (timestamp.id, "orders.logged_at"),
            ]

            for column in (date, other):
                with pytest.raises(HTTPException) as refused:
                    await refresh.upsert_refresh_policy(*scope, RefreshPolicyCreate(
                        refresh_mode="incremental", cron_expression=default.cron_expression,
                        incremental_column_id=column.id, incremental_append_only=True,
                    ), user)
                assert refused.value.status_code == 422
            assert (await refresh.get_refresh_policy(*scope, user)).refresh_mode == "scheduled"

            # Legacy callers may still supply a name. Persist the resolved identity.
            saved = await refresh.upsert_refresh_policy(*scope, RefreshPolicyCreate(
                refresh_mode="incremental", cron_expression=default.cron_expression,
                incremental_column="logged_at", incremental_append_only=True,
            ), user)
            assert saved.incremental_column_id == timestamp.id
            active = await refresh.get_refresh_policy(*scope, user)
            assert active.incremental_append_only is True
            frequency_edit = {
                "refresh_mode": "incremental",
                "cron_expression": "0 2 * * *",
                "incremental_column_id": timestamp.id,
            }
            revision_fields = {"id", "updated_at", "incremental_append_only"}
            stale_write = RefreshPolicyCreate(
                **frequency_edit,
                incremental_append_only=True,
                expected_policy=active.model_dump(mode="json", include=revision_fields),
            )

            resolve_options = refresh.incremental_options

            async def withdraw_during_validation(*args, **kwargs):
                options = await resolve_options(*args, **kwargs)
                async with sessions() as scheduler_db:
                    policy = await scheduler_db.get(AggregateRefreshPolicy, active.id)
                    policy.incremental_append_only = False
                    await scheduler_db.commit()
                return options

            with monkeypatch.context() as during_save:
                during_save.setattr(refresh, "incremental_options", withdraw_during_validation)
                with pytest.raises(HTTPException) as conflict:
                    await refresh.upsert_refresh_policy(*scope, stale_write, user)
                assert conflict.value.status_code == 409

            with pytest.raises(HTTPException) as conflict:
                await refresh.upsert_refresh_policy(*scope, stale_write, user)
            assert conflict.value.status_code == 409
            suspended = await refresh.get_refresh_policy(*scope, user)
            assert suspended.incremental_append_only is False
            assert suspended.cron_expression == active.cron_expression

            changed = await refresh.upsert_refresh_policy(*scope, RefreshPolicyCreate(
                **frequency_edit,
                incremental_append_only=False,
                expected_policy=suspended.model_dump(mode="json", include=revision_fields),
            ), user)
            assert changed.refresh_mode == "incremental"
            assert changed.cron_expression == frequency_edit["cron_expression"]
            assert changed.incremental_append_only is False

            resumed = await refresh.upsert_refresh_policy(*scope, RefreshPolicyCreate(
                **frequency_edit,
                incremental_append_only=True,
                expected_policy=changed.model_dump(mode="json", include=revision_fields),
            ), user)
            assert resumed.incremental_append_only is True
            assert (await refresh.get_refresh_policy(*scope, user)).incremental_append_only is True
            async with sessions() as db:
                (await db.get(DataTarget, target.id)).project_connection_id = separate.id
                await db.commit()
            unavailable = await refresh.get_incremental_options(*scope, user)
            assert unavailable.columns == []
            assert unavailable.unavailable_reason == "crossDatabase"
        finally:
            await engine.dispose()
