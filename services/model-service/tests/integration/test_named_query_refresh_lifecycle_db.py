"""Real-Postgres proofs for Named Query failure recovery and lock ordering."""
from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone
from contextlib import asynccontextmanager

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from shared.db.model_lock import acquire_model_definition_lock
from shared.model_snapshot.cascade_delete import delete_model_cascade
from shared.model_snapshot.snapshot_owned_tables import derive, reset_cache
from shared.named_query.refresh import _recover_failed_refresh_state
from shared.db.models import Dimension, FactGroup, FactGroupTableBinding, Model, ModelParameter, ModelVersion, NamedQuery, NamedQueryArtifact, NamedSet, PhysicalCleanupTask, ProjectConnection, UserAccessBinding, UserDefinedAttribute

from tests.integration.test_cascade_delete_model_lock_db import (
    _DB_URL,
    _record_named_query_build_location,
    _seed_model_with_named_query,
    _seed_project,
)
from tests.integration.test_table_classification_db import _seed, _patch_sessions
from tests.integration.test_versioning_consistency_db import _real_source_credentials


pytestmark = [pytest.mark.integration]


@asynccontextmanager
async def _persistent_isolated_schema(pool):
    # Only the data changes here; migrations that ALTER physical definitions
    # must use a fresh schema. The pool checks catalog parity on return.
    async with pool.schema(_DB_URL) as schema:
        engine = create_async_engine(
            _DB_URL, future=True,
            connect_args={"server_settings": {"search_path": schema}},
        )
        try:
            factory = async_sessionmaker(engine, expire_on_commit=False)
            yield factory, schema
        finally:
            await engine.dispose()


async def _abort_transaction(session) -> None:
    """Leave a real asyncpg transaction aborted, as a failed metadata write does."""
    with pytest.raises(DBAPIError):
        await session.execute(text("SELECT * FROM l10_missing_metadata_table"))


def _patch_named_query_authoring(monkeypatch, factory):
    from src.api import named_queries, tables, versions
    from shared.model_snapshot import consistent_read
    _patch_sessions(monkeypatch, factory)
    for module in (named_queries, versions):
        monkeypatch.setattr(module, "get_tenant_db", tables.get_tenant_db)
        monkeypatch.setattr(module, "acquire_model_definition_lock", acquire_model_definition_lock)

    async def snapshot_factory(_tenant):
        return factory
    monkeypatch.setattr(consistent_read, "get_tenant_snapshot_session_factory", snapshot_factory)


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_scheduled_refresh_persists_a_failed_preflight_attempt(monkeypatch, tenant_schema_pool):
    """Bug-13732."""
    from shared.db.models import NamedQueryRefreshRun
    from shared.named_query import refresh

    monkeypatch.setattr(refresh, "_mint_service_token", lambda _tenant: "test-service-token")
    async with _persistent_isolated_schema(tenant_schema_pool) as (factory, _schema):
        async with factory() as db:
            project_id, connection_id = await _seed_project(db)
            model_id, _target, _artifact, query_id, _run = await _seed_model_with_named_query(
                db, project_id, connection_id, "scheduled-preflight",
            )
            version = ModelVersion(
                model_id=model_id, version_number=1, created_by="modeler",
                snapshot_json={"named_queries": {"malformed": True}},
            )
            db.add(version)
            await db.flush()
            model = await db.get(Model, model_id)
            model.deployed_version_id = version.id
            await db.commit()

        async with factory() as db:
            run = await refresh.refresh_named_query_artifact(query_id, db, triggered_by="scheduler")
            run_id = run.id
        async with factory() as db:
            failed = await db.get(NamedQueryRefreshRun, run_id)
            assert failed.named_query_id == query_id
            assert failed.status == "failed"
            assert failed.started_at <= failed.completed_at
            assert "snapshot" in failed.error_message.lower()


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_rolled_back_scheduled_start_waits_for_next_daily_refresh(monkeypatch, tenant_schema_pool):
    from datetime import datetime, timedelta
    from pathlib import Path
    import sys
    from unittest.mock import AsyncMock, patch

    import src
    from shared.db.models import NamedQueryRefreshPolicy, NamedQueryRefreshRun
    from shared.named_query import refresh

    # Exercise the scheduler's actual persisted-attempt query in the same isolated schema.
    scheduler_src = Path(__file__).resolve().parents[3] / "scheduler" / "src"
    with patch.dict(sys.modules), patch.dict(vars(src), __path__=[*src.__path__, str(scheduler_src)]):
        from src.jobs import named_query_refresh as job

    async with _persistent_isolated_schema(tenant_schema_pool) as (factory, _schema):
        async with factory() as db:
            project_id, connection_id = await _seed_project(db)
            model_id, _, artifact_id, query_id, previous_id = await _seed_model_with_named_query(
                db, project_id, connection_id, "registration",
            )
            version = ModelVersion(
                model_id=model_id, version_number=1, created_by="modeler",
                snapshot_json={"named_queries": [{
                    "id": str(query_id), "name": "orders_registration",
                    "definition_sql": "SELECT id FROM orders",
                }]},
            )
            db.add(version)
            await db.flush()
            model = await db.get(Model, model_id)
            model.deployed_version_id = version.id
            artifact = await db.get(NamedQueryArtifact, artifact_id)
            artifact.status = "stale"
            policy = await db.scalar(select(NamedQueryRefreshPolicy).where(
                NamedQueryRefreshPolicy.named_query_id == query_id,
            ))
            policy.cron_expression = "0 0 * * *"
            await db.commit()

        async def source_connection(_model_id, db):
            return await db.get(ProjectConnection, connection_id)

        pending = []

        async def abort_registration(db, artifact, model_id, run_id, *args):
            await db.flush()
            run = await db.get(NamedQueryRefreshRun, run_id)
            pending.append((run.id, run.started_at))
            await _abort_transaction(db)
            raise RuntimeError("build registration aborted")

        monkeypatch.setattr(refresh, "_mint_service_token", lambda _tenant: "test-service-token")
        monkeypatch.setattr(refresh, "_validate_definition_via_router", AsyncMock(return_value=None))
        monkeypatch.setattr(refresh, "resolve_source_connection", source_connection)
        monkeypatch.setattr(refresh, "register_source_update_build", abort_registration)
        async with factory() as db:
            await refresh.refresh_named_query_artifact(query_id, db, triggered_by="scheduler")

        async with factory() as db:
            failed = (await db.scalars(select(NamedQueryRefreshRun).where(
                NamedQueryRefreshRun.named_query_id == query_id,
                NamedQueryRefreshRun.id != previous_id,
            ))).one()
            assert pending == [(failed.id, failed.started_at)]
            assert failed.started_at <= failed.completed_at
            assert failed.status == "failed" and failed.triggered_by == "scheduler"
            assert failed.error_message == "build registration aborted"
            artifact = await db.get(NamedQueryArtifact, artifact_id)
            assert artifact.status == "stale" and artifact.active_refresh_run_id == previous_id
            assert artifact.physical_table_name == "nq_registration_result" and artifact.row_count == 1
            now = failed.completed_at

            class SweepClock(datetime):
                @classmethod
                def now(cls, tz=None):
                    return now

            monkeypatch.setattr(job, "datetime", SweepClock)
            monkeypatch.setattr(job, "system_snapshot_get", lambda _key: 1)
            dispatch = AsyncMock(return_value=True)
            assert await job.refresh_due_named_queries(db, full_refresh_fn=dispatch) == 0
            dispatch.assert_not_awaited()
            now = now.replace(hour=0, minute=1, second=0, microsecond=0) + timedelta(days=1)
            assert await job.refresh_due_named_queries(db, full_refresh_fn=dispatch) == 1
            dispatch.assert_awaited_once_with(query_id, db, triggered_by="scheduler", tenant_id=None)


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_named_query_rename_persists_fresh_reads_and_saved_deployed_snapshot(client, monkeypatch, tenant_schema_pool):
    """Bug-13105: publication uses a real authority fence with default system settings."""
    from src.api import versions
    from tests.conftest import app
    async with _persistent_isolated_schema(tenant_schema_pool) as (factory, _schema):
        async with factory() as seed:
            project, model_id, _source, table_id, *_ = await _seed(seed)
            model = await seed.get(Model, model_id)
            group = FactGroup(model_id=model_id, name="Fact", slug="fact")
            seed.add(group)
            await seed.flush()
            seed.add(FactGroupTableBinding(fact_group_id=group.id, model_table_id=table_id))
            query = NamedQuery(model_id=model_id, name="OriginalOrders", definition_sql=f'SELECT amount FROM "{model.slug}"', output_columns=[{"name": "amount", "type": "number"}], shape="projection")
            seed.add_all([
                query,
                ModelParameter(model_id=model_id, name="@ReservedParameter", param_type="string"),
                NamedSet(model_id=model_id, name="ReservedList", expression="{}"),
            ])
            await seed.commit()
            query_id = query.id
        _patch_named_query_authoring(monkeypatch, factory)
        # System defaults are unrelated to this tenant snapshot/name boundary.
        async def system_defaults():
            yield None
        monkeypatch.setitem(app.dependency_overrides, versions.get_system_db, system_defaults)
        base = f"/api/v1/projects/{project}/models/{model_id}"
        path = base + f"/named-queries/{query_id}"
        for collision in ["reservedparameter", "RESERVEDLIST"]:
            refused = await client.patch(path, json={"name": collision})
            assert refused.status_code == 409, refused.text
            async with factory() as check:
                assert (await check.get(NamedQuery, query_id)).name == "OriginalOrders"
        renamed = await client.patch(path, json={"name": "RenamedOrders"})
        assert renamed.status_code == 200, renamed.text
        fresh = await client.get(path)
        assert fresh.status_code == 200 and fresh.json()["name"] == "RenamedOrders", fresh.text
        saved = await client.post(base + "/versions", json={})
        assert saved.status_code == 200, saved.text
        version_id = saved.json()["id"]
        deployed = await client.post(base + "/deploy", json={"version_id": version_id})
        assert deployed.status_code == 200, deployed.text
        async with factory() as check:
            model = await check.get(Model, model_id)
            version = await check.get(ModelVersion, model.deployed_version_id)
            names = {row["name"] for row in version.snapshot_json["named_queries"]}
            assert "RenamedOrders" in names and "OriginalOrders" not in names


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_concurrent_named_query_renames_keep_one_case_insensitive_namespace_winner(client, monkeypatch, tenant_schema_pool):
    async with _persistent_isolated_schema(tenant_schema_pool) as (factory, _schema):
        async with factory() as seed:
            project, model_id, *_ = await _seed(seed)
            queries = [NamedQuery(model_id=model_id, name=name, definition_sql="SELECT 1", output_columns=[{"name": "value", "type": "number"}], shape="projection") for name in ["FirstQuery", "SecondQuery"]]
            seed.add_all(queries)
            await seed.commit()
            ids = [query.id for query in queries]
        _patch_named_query_authoring(monkeypatch, factory)
        base = f"/api/v1/projects/{project}/models/{model_id}/named-queries"
        prefixed = await client.patch(base + f"/{ids[0]}", json={"name": "@Orders"})
        assert prefixed.status_code == 200, prefixed.text
        conflict = await client.patch(base + f"/{ids[1]}", json={"name": "orders"})
        assert conflict.status_code == 409, conflict.text
        results = await asyncio.gather(*[
            client.patch(base + f"/{query_id}", json={"name": name})
            for query_id, name in zip(ids, ["SharedName", "SHAREDNAME"])
        ])
        assert sorted(result.status_code for result in results) == [200, 409], [result.text for result in results]
        async with factory() as check:
            names = (await check.execute(select(NamedQuery.name).where(NamedQuery.model_id == model_id))).scalars().all()
            assert sum(name.lower() == "sharedname" for name in names) == 1


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_named_query_saves_output_types_from_the_governed_bind(client, monkeypatch, tenant_schema_pool):
    """Bug-18051."""
    from src.api import named_queries

    async def validate(*_args, **_kwargs):
        return {
            "ok": True,
            "dimension_types": {
                "calculated_number": "numeric(12,2)",
                "calculated_boolean": "boolean",
                "calculated_date": "date",
                "calculated_text": "text",
                "calculated_timestamp": "timestamp without time zone",
            },
        }

    async with _persistent_isolated_schema(tenant_schema_pool) as (factory, _schema):
        async with factory() as db:
            project_id, model_id, _source, table_id, *_ = await _seed(db)
            model = await db.get(Model, model_id)
            slug = model.slug
            await acquire_model_definition_lock(db, model_id)
            # The draft declaration deliberately differs from the governed bind.
            field = UserDefinedAttribute(
                model_id=model_id, table_id=table_id, name="calculated_number",
                expression="'orders'", output_data_type="text", validated=True,
            )
            db.add(field)
            await db.flush()
            db.add(Dimension(model_id=model_id, name=field.name, user_defined_attribute_id=field.id))
            await db.commit()

        _patch_named_query_authoring(monkeypatch, factory)
        monkeypatch.setattr(named_queries, "_validate_via_router", validate)
        path = f"/api/v1/projects/{project_id}/models/{model_id}/named-queries"
        definition = (
            "SELECT calculated_number AS ordered_amount, calculated_boolean, "
            f'calculated_date, calculated_text, calculated_timestamp FROM "{slug}"'
        )
        columns = [
            {"name": "ordered_amount", "type": "number"},
            {"name": "calculated_boolean", "type": "boolean"},
            {"name": "calculated_date", "type": "date"},
            {"name": "calculated_text", "type": "string"},
            {"name": "calculated_timestamp", "type": "timestamp"},
        ]
        validated = await client.post(f"{path}/validate", json={"definition_sql": definition})
        assert validated.status_code == 200, validated.text
        assert validated.json()["output_columns"] == columns
        created = await client.post(path, json={
            "name": "CalculatedOrders", "definition_sql": definition, "column_cap": len(columns),
        })
        assert created.status_code == 201, created.text
        assert created.json()["output_columns"] == columns
        query_id = uuid.UUID(created.json()["id"])
        updated = await client.patch(f"{path}/{query_id}", json={
            "definition_sql": definition.replace("ordered_amount", "report_amount"),
        })
        assert updated.status_code == 200, updated.text
        columns[0] = {"name": "report_amount", "type": "number"}
        assert updated.json()["output_columns"] == columns
        async with factory() as fresh:
            assert (await fresh.get(NamedQuery, query_id)).output_columns == columns


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
@pytest.mark.parametrize("fail_commit", [True, False])
async def test_named_query_delete_commits_metadata_before_dropping_storage(client, monkeypatch, tenant_schema_pool, fail_commit, capsys):
    from shared.connector_qualify import quote_table_ref
    from shared.source_executor import execute_source_ddl
    from shared.source_pool import close_all_pools, reset_pool_manager_state
    from shared.tests.real_pg import registered_tenant_authority
    from src.api import named_queries

    async with (
        registered_tenant_authority(_DB_URL, monkeypatch, tenant_id="test-tenant"),
        _persistent_isolated_schema(tenant_schema_pool) as (factory, schema),
    ):
        physical_table = "nq_delete_" + uuid.uuid4().hex
        table_ref = f"{schema}.{physical_table}"
        quoted = quote_table_ref("postgresql", table_ref)
        async with factory() as seed:
            project_id, connection_id = await _seed_project(seed)
            model_id, target_id, artifact_id, query_id, _run = await _seed_model_with_named_query(seed, project_id, connection_id, "delete")
            connection = await seed.get(ProjectConnection, connection_id)
            connection.encrypted_credentials = _real_source_credentials()
            artifact = await seed.get(NamedQueryArtifact, artifact_id)
            artifact.target_schema = schema
            artifact.physical_table_name = physical_table
            await _record_named_query_build_location(seed, artifact_id)
            seed.add(UserAccessBinding(project_id=project_id, user_identity="user@example.com", role="admin"))
            await seed.commit()
        _patch_named_query_authoring(monkeypatch, factory)
        if fail_commit:
            async def failing_db(_tenant):
                async with factory() as db:
                    db.info["tenant_id"] = "test-tenant"
                    async def fail():
                        raise RuntimeError("injected metadata commit failure")
                    monkeypatch.setattr(db, "commit", fail)
                    try:
                        yield db
                    finally:
                        await db.rollback()
            monkeypatch.setattr(named_queries, "get_tenant_db", failing_db)
        try:
            await execute_source_ddl(connection, f"CREATE TABLE {quoted} (id integer)", tenant_slug="test-tenant")
            path = f"/api/v1/projects/{project_id}/models/{model_id}/named-queries/{query_id}"
            if fail_commit:
                with pytest.raises(RuntimeError, match="injected metadata commit failure"):
                    await client.delete(path)
            else:
                response = await client.delete(path)
                assert response.status_code == 204, response.text
            async with factory() as check:
                exists = (await check.execute(text("SELECT to_regclass(:table) IS NOT NULL"), {"table": table_ref})).scalar_one()
                assert (await check.get(NamedQuery, query_id) is not None) is fail_commit
                assert exists is fail_commit
                tasks = list((await check.execute(select(PhysicalCleanupTask).where(PhysicalCleanupTask.artifact_id == artifact_id))).scalars())
                if fail_commit:
                    assert tasks == []
                else:
                    assert len(tasks) == 1 and tasks[0].status == "succeeded"
        finally:
            await execute_source_ddl(connection, f"DROP TABLE IF EXISTS {quoted}", tenant_slug="test-tenant")
            async with factory() as check:
                assert (await check.execute(text("SELECT to_regclass(:table)"), {"table": table_ref})).scalar_one() is None
            # remove_pool was removed by Bug-11311; close this test's source pool.
            await close_all_pools()
            reset_pool_manager_state()
            with capsys.disabled():
                print(f"G18 owned physical fixture absent: {table_ref}; project={project_id}; connection={connection_id}")


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_bug9193_aborted_refresh_session_recovers_failure_without_recreation(tenant_schema_pool):
    """Rollback-first recovery stamps existing rows and never recreates deleted ones."""
    from shared.db.models import NamedQueryRefreshRun
    async with _persistent_isolated_schema(tenant_schema_pool) as (factory, _schema):
        async with factory() as seed:
            project_id, connection_id = await _seed_project(seed)
            model_id, _target_id, artifact_id, named_query_id, run_id = (
                await _seed_model_with_named_query(
                    seed, project_id, connection_id, "aborted"
                )
            )
            await seed.execute(
                text(
                    "UPDATE named_query_refresh_runs SET status = 'running' "
                    "WHERE id = :rid"
                ),
                {"rid": run_id},
            )
            await seed.execute(
                text(
                    "UPDATE named_query_artifacts SET status = 'invalidating' "
                    "WHERE id = :aid"
                ),
                {"aid": artifact_id},
            )
            await seed.commit()

        async with factory() as refresh_db:
            await _abort_transaction(refresh_db)
            recovered = await _recover_failed_refresh_state(
                refresh_db,
                named_query_id=named_query_id,
                model_id=model_id,
                run_id=run_id,
                artifact_id=artifact_id,
                reason="metadata connection aborted",
            )
            assert recovered is not None
            assert recovered.id == run_id
            assert recovered.status == "failed"

        async with factory() as check:
            run_status = await check.execute(
                text("SELECT status FROM named_query_refresh_runs WHERE id = :rid"),
                {"rid": run_id},
            )
            artifact_status = await check.execute(
                text("SELECT status FROM named_query_artifacts WHERE id = :aid"),
                {"aid": artifact_id},
            )
            assert run_status.scalar_one() == "failed"
            assert artifact_status.scalar_one() == "failed"

        # Bug-18394: a scheduled start that rolled back leaves the served result
        # in place and tells the author that its latest refresh failed.
        for status, reason in (("fresh", "start aborted"), ("stale", None)):
            async with factory() as db:
                await db.execute(
                    text("UPDATE named_query_artifacts SET status = :s, failure_reason = NULL WHERE id = :aid"),
                    {"s": status, "aid": artifact_id},
                )
                await db.commit()
            async with factory() as refresh_db:
                await _abort_transaction(refresh_db)
                aborted = await _recover_failed_refresh_state(
                    refresh_db, named_query_id=named_query_id, model_id=model_id,
                    run_id=None, artifact_id=None, reason="start aborted",
                    scheduled_started_at=datetime.now(timezone.utc),
                )
                assert aborted is not None and aborted.status == "failed"
            async with factory() as check:
                assert (await check.execute(
                    text("SELECT status, failure_reason FROM named_query_artifacts WHERE id = :aid"),
                    {"aid": artifact_id},
                )).one() == (status, reason)

        # Bug-19591: a stale result that was never built shows its failed refresh;
        # one that was built keeps its state.
        for built_at, expected in ((datetime.now(timezone.utc), ("stale", None)), (None, ("failed", "source refused"))):
            async with factory() as db:
                artifact = await db.get(NamedQueryArtifact, artifact_id)
                artifact.status, artifact.failure_reason, artifact.last_refresh_at = "stale", None, built_at
                failed_run = NamedQueryRefreshRun(
                    named_query_id=named_query_id, refresh_mode="full", triggered_by="api", status="running",
                )
                db.add(failed_run)
                await db.commit()
                failed_run_id = failed_run.id
            async with factory() as db:
                recovered = await _recover_failed_refresh_state(
                    db, named_query_id=named_query_id, model_id=model_id,
                    run_id=failed_run_id, artifact_id=artifact_id, reason="source refused",
                )
                assert recovered is not None and recovered.status == "failed"
            async with factory() as check:
                artifact = await check.get(NamedQueryArtifact, artifact_id)
                assert (artifact.status, artifact.failure_reason) == expected

        async with factory() as db:
            manual = NamedQueryRefreshRun(
                named_query_id=named_query_id, refresh_mode="full", triggered_by="api", status="queued",
            )
            db.add(manual)
            await db.commit()
            manual_id = manual.id
            await db.delete(manual)
            await db.commit()
        async with factory() as db:
            assert await _recover_failed_refresh_state(
                db, named_query_id=named_query_id, model_id=model_id,
                run_id=manual_id, artifact_id=artifact_id, reason="manual run removed",
            ) is None
            assert await db.get(NamedQueryRefreshRun, manual_id) is None

        # A concurrent model delete wins by identity; recovery must not recreate
        # either row after the owner has disappeared.
        async with factory() as deleter:
            deleter.info["tenant_id"] = _schema.removesuffix("_meta")
            errors = await delete_model_cascade(deleter, model_id)
            assert errors == [], errors
            await deleter.commit()
        async with factory() as refresh_db:
            await _abort_transaction(refresh_db)
            assert (
                await _recover_failed_refresh_state(
                    refresh_db,
                    named_query_id=named_query_id,
                    model_id=model_id,
                    run_id=run_id,
                    artifact_id=artifact_id,
                    reason="deleted concurrently",
                )
                is None
            )
        reset_cache()
        _tables, unresolved = derive()
        assert unresolved == ()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "holder_kind", ["deploy", "revert", "model_delete"],
)
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_bug9193_refresh_recovery_waits_for_definition_holders(tenant_schema_pool, holder_kind):
    """Refresh failure writes wait behind deploy/revert/delete's real lock."""
    async with _persistent_isolated_schema(tenant_schema_pool) as (factory, _schema):
        async with factory() as seed:
            project_id, connection_id = await _seed_project(seed)
            model_id, _target_id, artifact_id, named_query_id, run_id = (
                await _seed_model_with_named_query(
                    seed, project_id, connection_id, holder_kind
                )
            )
            await seed.execute(
                text(
                    "UPDATE named_query_refresh_runs SET status = 'running' "
                    "WHERE id = :rid"
                ),
                {"rid": run_id},
            )
            await seed.execute(
                text(
                    "UPDATE named_query_artifacts SET status = 'invalidating' "
                    "WHERE id = :aid"
                ),
                {"aid": artifact_id},
            )
            await seed.commit()

        holder = factory()
        refresh_db = factory()
        recovery = None
        try:
            # These are the same shared transaction advisory-lock holders used
            # by deploy, revert, and the canonical model-delete primitive.
            await acquire_model_definition_lock(holder, model_id)
            await _abort_transaction(refresh_db)
            recovery = asyncio.create_task(
                _recover_failed_refresh_state(
                    refresh_db,
                    named_query_id=named_query_id,
                    model_id=model_id,
                    run_id=run_id,
                    artifact_id=artifact_id,
                    reason=f"holder={holder_kind}",
                )
            )
            await asyncio.sleep(0.25)
            assert not recovery.done(), (
                f"refresh failure metadata write crossed the {holder_kind} "
                "model-definition lock before the holder released it"
            )
            run_status = await holder.execute(
                text("SELECT status FROM named_query_refresh_runs WHERE id = :rid"),
                {"rid": run_id},
            )
            artifact_status = await holder.execute(
                text("SELECT status FROM named_query_artifacts WHERE id = :aid"),
                {"aid": artifact_id},
            )
            assert run_status.scalar_one() == "running"
            assert artifact_status.scalar_one() == "invalidating"

            await holder.rollback()
            recovered = await asyncio.wait_for(recovery, timeout=30)
            assert recovered is not None
            assert recovered.status == "failed"
        finally:
            if recovery is not None and not recovery.done():
                recovery.cancel()
                await asyncio.gather(recovery, return_exceptions=True)
            await holder.rollback()
            await refresh_db.rollback()
            await holder.close()
            await refresh_db.close()
