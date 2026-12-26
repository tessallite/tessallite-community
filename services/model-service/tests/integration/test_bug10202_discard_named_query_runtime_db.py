"""Bug-10202 (FMS-01): discard-draft keeps a refreshed Named Query coherent.

Real PostgreSQL: the artifact's ``active_refresh_run_id`` is a foreign key to
``named_query_refresh_runs``. The rehydrator rebuilds every Named Query row, so
the runtime state must be carried as one unit (history + pointer) or not at all.

Run with ``TESSALLITE_VERSIONING_DB_URL`` set (see test_versioning_consistency_db).
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import select

from shared.db.model_lock import acquire_model_definition_lock

from tests.integration.test_cascade_delete_model_lock_db import (
    _record_named_query_build_location,
    _seed_model_with_named_query,
    _seed_project,
)
from tests.integration.test_versioning_consistency_db import _DB_URL, _isolated_schema

pytestmark = [pytest.mark.integration]


async def _artifact(factory, nq_id):
    """The artifact row is re-minted by the rehydrator; look it up by query."""
    from shared.db.models import NamedQueryArtifact

    async with factory() as s:  # fresh session: only committed state
        return (await s.execute(
            select(NamedQueryArtifact)
            .where(NamedQueryArtifact.named_query_id == nq_id)
        )).scalar_one()


async def _discard(factory, model_id, snapshot, *, publishing=False) -> None:
    from shared.model_snapshot.rehydrator import RehydrationMode, rehydrate_into_live

    # The exact argument set discard_draft (api/versions.py) passes.
    async with factory() as s:
        await acquire_model_definition_lock(s, model_id)
        await rehydrate_into_live(
            model_id, snapshot, s,
            mode=RehydrationMode.RESTORE,
            restore_governance=False,
            preserve_aggregates=True,
            preserve_pockets=True,
            preserve_named_query_runtime=True,
            publishing_restore=publishing,
            actor="reviewer@test",
        )
        await s.commit()


async def _seed(factory, *, storage=None):
    from shared.db.models import NamedQueryArtifact
    from shared.model_snapshot.serialiser import snapshot_model

    async with factory() as s:
        project_id, connection_id = await _seed_project(s)
        model_id, _t, artifact_id, nq_id, run_id = await _seed_model_with_named_query(
            s, project_id, connection_id, "discard",
        )
        if storage:
            from shared.db.models import (
                DataSource, DataTarget, FactGroup, FactGroupTableBinding, Model, ModelTable, NamedQuery,
            )
            await acquire_model_definition_lock(s, model_id)
            (await s.get(Model, model_id)).slug = "orders"
            target = await s.get(DataTarget, _t)
            target.config = {"schema": storage}
            (await s.get(NamedQueryArtifact, artifact_id)).target_schema = storage
            source = DataSource(id=uuid.uuid4(), model_id=model_id, project_connection_id=connection_id,
                                source_type="postgresql", display_name="Orders", config={})
            s.add(source)
            await s.flush()
            fact = ModelTable(model_id=model_id, source_id=source.id, table_type="fact",
                              physical_name=f"{storage}.orders", alias="orders", display_name="Orders")
            group = FactGroup(model_id=model_id, name="Orders", slug="orders")
            s.add_all([fact, group])
            await s.flush()
            s.add(FactGroupTableBinding(fact_group_id=group.id, model_table_id=fact.id))
            query = await s.get(NamedQuery, nq_id)
            query.definition_sql = "SELECT id FROM orders"
            query.row_cap = 10
        await s.commit()
    async with factory() as s:
        snapshot = await snapshot_model(model_id, s)
    version_id = uuid.uuid4()
    async with factory() as s:
        art = await s.get(NamedQueryArtifact, artifact_id)
        art.row_manifest = {"build_refresh_run_id": str(run_id), "columns": ["id"]}
        art.built_for_version_id = version_id
        art.built_for_epoch = 2
        await s.commit()
    return model_id, artifact_id, nq_id, run_id, version_id, snapshot


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
@pytest.mark.parametrize("source_update_pending", [False, True])
async def test_discard_with_unchanged_named_query_keeps_run_and_runtime(tenant_schema_pool, source_update_pending):
    from shared.db.models import Model, NamedQueryArtifact, NamedQueryRefreshRun

    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        model_id, artifact_id, nq_id, run_id, version_id, snapshot = await _seed(factory)

        invalidated_at = datetime.now(timezone.utc) if source_update_pending else None
        async with factory() as s:
            artifact = await s.get(NamedQueryArtifact, artifact_id)
            artifact.physical_table_name = "nq_replacement"
            artifact.row_manifest = {**artifact.row_manifest, "physical_table_name": "nq_replacement"}
            if source_update_pending:
                model = await s.get(Model, model_id)
                model.source_update_epoch = 1
                artifact.status = "stale"
                artifact.source_update_epoch = 1
                artifact.source_invalidated_at = invalidated_at
                artifact.built_from_source_tables = ["public.orders"]
            await s.commit()

        await _discard(factory, model_id, snapshot)

        art = await _artifact(factory, nq_id)
        async with factory() as s:
            run = await s.get(NamedQueryRefreshRun, run_id)
        assert run is not None and run.named_query_id == nq_id
        assert art.id == artifact_id, "Bug-10215: operational row id preserved"
        assert art.active_refresh_run_id == run_id
        assert art.physical_table_name == "nq_replacement"
        assert art.status == ("stale" if source_update_pending else "fresh")
        assert art.source_update_epoch == (1 if source_update_pending else None)
        assert art.source_invalidated_at == invalidated_at
        if source_update_pending:
            assert art.built_from_source_tables == ["public.orders"]
        assert art.row_manifest["build_refresh_run_id"] == str(run_id)
        assert art.built_for_version_id == version_id
        assert art.built_for_epoch == 2


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_discard_with_edited_named_query_sql_resets_artifact(tenant_schema_pool):
    """Freshness never transfers to a different definition under the same id."""
    from shared.db.models import NamedQuery, NamedQueryRefreshRun

    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        model_id, _art, nq_id, run_id, _v, snapshot = await _seed(factory)
        async with factory() as s:  # draft edit: live SQL differs from saved
            nq = await s.get(NamedQuery, nq_id)
            nq.definition_sql = "SELECT id FROM orders WHERE id > 1"
            await s.commit()

        await _discard(factory, model_id, snapshot)

        art = await _artifact(factory, nq_id)
        async with factory() as s:
            runs = (await s.execute(
                select(NamedQueryRefreshRun.id)
                .where(NamedQueryRefreshRun.named_query_id == nq_id)
            )).scalars().all()
        assert art.status == "stale"
        assert art.active_refresh_run_id is None
        assert art.row_manifest is None
        assert art.built_for_version_id is None
        assert runs == [run_id], "refresh history survives even when state resets"


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_discard_with_changed_physical_target_resets_artifact(tenant_schema_pool):
    """A different physical generation never inherits the old manifest."""
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        model_id, _art, nq_id, _run, _v, snapshot = await _seed(factory)
        snap = dict(snapshot)
        snap["named_queries"] = [dict(nq) for nq in snapshot["named_queries"]]
        snap["named_queries"][0]["artifact"] = dict(
            snap["named_queries"][0]["artifact"],
            physical_table_name="nq_other_generation",
        )

        await _discard(factory, model_id, snap)

        art = await _artifact(factory, nq_id)
        assert art.physical_table_name == "nq_other_generation"
        assert art.status == "stale"
        assert art.active_refresh_run_id is None


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
@pytest.mark.parametrize("build_schema", ["analytics", "earlier_schema"])
async def test_discard_reconciles_the_previous_physical_schema(tenant_schema_pool, build_schema):
    """Bug-14734."""
    from shared.db.models import NamedQueryArtifact, PhysicalCleanupTask

    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        model_id, artifact_id, nq_id, run_id, _version_id, snapshot = await _seed(factory)
        snapshot["named_queries"][0]["artifact"]["target_schema"] = None
        async with factory() as db:
            artifact = await db.get(NamedQueryArtifact, artifact_id)
            artifact.target_schema = build_schema
            await _record_named_query_build_location(db, artifact_id)
            artifact.source_update_previous_manifest = {"manifest": artifact.row_manifest}
            artifact.row_manifest = None
            artifact.status = "stale"
            name = artifact.physical_table_name
            await db.commit()

        await _discard(factory, model_id, snapshot)

        async with factory() as db:
            tasks = (await db.scalars(select(PhysicalCleanupTask).where(
                PhysicalCleanupTask.artifact_id == artifact_id,
            ))).all()
        restored = await _artifact(factory, nq_id)
        if build_schema == "analytics":
            assert restored.active_refresh_run_id == run_id
            assert restored.target_schema == build_schema
            assert tasks == []
        else:
            assert restored.active_refresh_run_id is None
            assert [task.qualified_table_name for task in tasks] == [f"{build_schema}.{name}"]


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_bug10215_inflight_refresh_survives_discard_with_its_artifact_id(tenant_schema_pool):
    """A refresh worker loaded the artifact by id before the discard. The
    compatible artifact must keep that id, so the worker's finalisation or
    failure recovery lands on it instead of stranding it 'invalidating'."""
    from sqlalchemy import text

    from shared.db.models import NamedQueryRefreshRun
    from shared.named_query.refresh import _recover_failed_refresh_state

    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        model_id, artifact_id, nq_id, run_id, _v, snapshot = await _seed(factory)
        async with factory() as s:  # refresh R committed its 'invalidating' start
            await s.execute(
                text("UPDATE named_query_refresh_runs SET status='running' WHERE id=:r"),
                {"r": run_id},
            )
            await s.execute(
                text("UPDATE named_query_artifacts SET status='invalidating' WHERE id=:a"),
                {"a": artifact_id},
            )
            await s.commit()

        await _discard(factory, model_id, snapshot)

        art = await _artifact(factory, nq_id)
        assert art.id == artifact_id, "the worker's artifact id must survive"
        assert art.status == "invalidating"

        async with factory() as worker:  # R's build fails; recovery by its ids
            recovered = await _recover_failed_refresh_state(
                worker, named_query_id=nq_id, model_id=model_id, run_id=run_id,
                artifact_id=artifact_id, reason="source error",
            )
        assert recovered is not None
        art = await _artifact(factory, nq_id)
        async with factory() as s:
            run = await s.get(NamedQueryRefreshRun, run_id)
        assert run.status == "failed"
        assert art.status == "failed", "no ownerless 'invalidating' artifact"


def _saved_before_first_refresh(snapshot, nq_id):
    """The snapshot a Save produces before the query's first refresh: the
    Named Query is present, its artifact is not (Bug-10255 / R4-02)."""
    from copy import deepcopy

    saved = deepcopy(snapshot)
    for query in saved["named_queries"]:
        if str(query["id"]) == str(nq_id):
            query["artifact"] = None
    return saved


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_bug10255_first_refreshed_after_save_artifact_survives_discard(tenant_schema_pool):
    """Save, first refresh, unrelated draft edit, Discard: the unchanged query
    keeps its artifact (original id), freshness, run pointer and binding."""
    from shared.db.models import NamedQueryRefreshRun

    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        model_id, art_id, nq_id, run_id, version_id, snapshot = await _seed(factory)

        await _discard(factory, model_id, _saved_before_first_refresh(snapshot, nq_id))

        art = await _artifact(factory, nq_id)
        assert art.id == art_id
        assert art.status == "fresh"
        assert art.active_refresh_run_id == run_id
        assert art.row_manifest == {"build_refresh_run_id": str(run_id), "columns": ["id"]}
        assert art.built_for_version_id == version_id
        async with factory() as s:
            assert await s.get(NamedQueryRefreshRun, run_id) is not None


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
@pytest.mark.parametrize("publishing, saved_location", [(False, False), (True, False), (True, True)])
async def test_changed_definition_queues_only_on_publication(
    tenant_schema_pool, publishing, saved_location, monkeypatch,
):
    """After a draft SQL edit, freshness never transfers to
    the restored definition, and the old physical table is handed to the durable
    cleanup path instead of being leaked."""
    from shared.db.models import NamedQuery, NamedQueryArtifact, PhysicalCleanupTask

    async with _isolated_schema(pool=None if publishing else tenant_schema_pool) as (factory, _schema):
        model_id, art_id, nq_id, _run, _v, snapshot = await _seed(factory, storage=_schema if publishing else None)
        async with factory() as s:
            await acquire_model_definition_lock(s, model_id)
            nq = await s.get(NamedQuery, nq_id)
            nq.definition_sql = "SELECT id FROM orders WHERE id > 1"
            await _record_named_query_build_location(s, art_id)
            if publishing:
                from sqlalchemy import text
                await s.execute(text("CREATE TABLE nq_discard_result (id integer)"))
            await s.commit()

        saved = snapshot if saved_location else _saved_before_first_refresh(snapshot, nq_id)
        for query in saved["named_queries"]:
            query["refresh_policy"] = None
        await _discard(factory, model_id, saved, publishing=publishing)

        async with factory() as s:
            remaining = (await s.execute(
                select(NamedQueryArtifact)
                .where(NamedQueryArtifact.named_query_id == nq_id)
            )).scalars().all()
            tasks = (await s.execute(
                select(PhysicalCleanupTask)
                .where(PhysicalCleanupTask.artifact_id == (nq_id if publishing else art_id))
            )).scalars().all()
        if publishing:
            pending, = remaining
            assert pending.id != art_id and pending.physical_table_name != "nq_discard_result"
            assert pending.status == "stale" and pending.publication_rebuild
            assert pending.row_manifest is pending.active_refresh_run_id is None
            assert pending.built_for_version_id is pending.reuse_version_id is pending.build_select_sql is None
        else:
            assert remaining == []
        assert [t.artifact_kind for t in tasks] == ["named_query"]
        if publishing:
            assert tasks[0].qualified_table_name == f"{_schema}.nq_discard_result"
            await _recover_manual_result(factory, _schema, saved, model_id, nq_id, monkeypatch)


async def _recover_manual_result(factory, schema, saved, model_id, nq_id, monkeypatch):
    import sys
    from pathlib import Path
    from unittest.mock import AsyncMock, patch

    import src
    from sqlalchemy import text
    from shared.db.models import Model, ModelVersion
    from shared.model_snapshot.cascade_delete import delete_model_cascade
    from shared.physical_cleanup import drain_physical_cleanup_tasks
    from shared.named_query import refresh
    from shared.tests.real_pg import registered_tenant_authority

    scheduler_src = Path(__file__).resolve().parents[3] / "scheduler" / "src"
    with patch.dict(sys.modules), patch.dict(vars(src), __path__=[*src.__path__, str(scheduler_src)]):
        from src.jobs import named_query_refresh as job

    async def compile_orders(_model, sql, _token):
        assert sql == "SELECT id FROM orders"
        return f'SELECT id FROM "{schema}".orders'

    monkeypatch.setattr(job, "system_snapshot_get", lambda key: 6)
    monkeypatch.setattr(refresh, "_validate_definition_via_router", AsyncMock(return_value=None))
    monkeypatch.setattr(refresh, "_get_rewritten_sql", compile_orders)
    async with registered_tenant_authority(_DB_URL, monkeypatch) as tenant, factory() as db:
        db.info["tenant_id"] = tenant
        await acquire_model_definition_lock(db, model_id)
        version = ModelVersion(model_id=model_id, version_number=1, snapshot_json=saved, created_by="fixture")
        db.add(version)
        await db.flush()
        model = await db.get(Model, model_id)
        model.deployed_version_id, model.deploy_epoch = version.id, 3
        await db.execute(text("CREATE TABLE orders (id integer)"))
        await db.execute(text("INSERT INTO orders VALUES (1), (2)"))
        await db.commit()
        count = await job.refresh_due_named_queries(db, tenant_id=tenant)
        replacement = await _artifact(factory, nq_id)
        assert count == 1, replacement.failure_reason
        assert replacement.status == "fresh" and not replacement.publication_rebuild
        assert replacement.built_for_version_id == version.id and replacement.built_for_epoch == 3
        table = f'"{schema}"."{replacement.physical_table_name}"'
        await drain_physical_cleanup_tasks(db, raise_on_error=True)
        assert await db.scalar(text(f"SELECT to_regclass('{schema}.nq_discard_result')")) is None
        assert list(await db.scalars(text(f"SELECT id FROM {table} ORDER BY id"))) == [1, 2]
        await delete_model_cascade(db, model_id)
        await db.commit()
        await drain_physical_cleanup_tasks(db, raise_on_error=True)
        assert await db.scalar(text(f"SELECT to_regclass('{table}')")) is None
        await db.execute(text("DROP TABLE orders"))
        await db.commit()
