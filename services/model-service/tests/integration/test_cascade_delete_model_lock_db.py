"""Real-Postgres proof that ``delete_model_cascade`` serialises on the per-model
advisory lock and agrees with migration ``0194``'s lock-then-write order.

The defect these pin (both halves live on main before this lane):

  1. ``shared/model_snapshot/cascade_delete.py::delete_model_cascade`` took NO
     per-model advisory lock, so a model DELETE, a project DELETE, and a
     project import in ``replace`` mode could all run right through a concurrent
     Save / revert / tenant migration that held the lock on the same model.
  2. It reached ``joins`` (and every other snapshot-owned table) BEFORE the
     ``models`` row and before any lock. ``0194._lock_models`` documents the
     opposite order in as many words — advisory lock for every affected model
     first, ``joins`` rows second — because the API's Save/revert path does the
     same, and "backfilling the live rows before taking the advisory lock would
     invert that order, and an ABBA deadlock aborts the whole transaction with
     an opaque 40P01".

Why a real database. Every assertion here is about what two concurrent
PostgreSQL transactions do to each other: advisory-lock waits, FK ``KEY SHARE``
locks on ``models``, row locks on ``joins``, and the deadlock detector. A mocked
session can express none of them, and the mocked unit guard in
``optimizer/tests/test_cascade_delete_physical_tables.py`` deliberately only
pins statement ORDER — not that the order actually serialises anything.

Skipped unless ``TESSALLITE_VERSIONING_DB_URL`` (or the importer-harness URL)
points at a reachable Postgres.

Run:
    cd tessallite/services/model-service
    TESSALLITE_VERSIONING_DB_URL=postgresql+asyncpg://user:pw@localhost:5432/db \
      pytest tests/integration/test_cascade_delete_model_lock_db.py -v
"""
from __future__ import annotations

import asyncio
import uuid
from contextlib import asynccontextmanager

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from shared.db.model_lock import acquire_model_definition_lock
from shared.db.model_write_lock_guard import guard_mode
from shared.model_snapshot.cascade_delete import (
    delete_model_cascade,
    delete_project_cascade,
)

from .lock_wait import wait_for_advisory_waiter

from tests.integration.test_versioning_consistency_db import (  # noqa: E402
    _DB_URL,
    _isolated_schema as _versioning_schema,
)

pytestmark = [pytest.mark.integration]

#: PostgreSQL SQLSTATE for a detected deadlock.
_DEADLOCK = "40P01"


@asynccontextmanager
async def _isolated_schema(**kwargs):
    async with _versioning_schema(**kwargs) as (factory, schema):
        factory.configure(info={"tenant_id": schema})
        yield factory, schema


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
@pytest.mark.parametrize("operation", ["replace", "delete"])
@pytest.mark.parametrize("child_kind", ["dimension", "program", "access"])
async def test_project_cascade_serializes_model_locked_project_child_creation(
    tenant_schema_pool, operation, child_kind,
):
    """Bug-12089: project FK checks cannot invert project/model lock order."""
    from shared.db.models import (
        ConformedDimension, Model, Project, ProjectCrossModelRecipe, UserAccessBinding,
    )
    from shared.model_snapshot.project_rehydrator import import_project

    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as seed:
            project_id, connection_id = await _seed_project(seed)
            model_id, _ = await _seed_model_with_children(seed, project_id, connection_id)
            slug = (await seed.get(Project, project_id)).slug
            await seed.commit()

        locked, release = asyncio.Event(), asyncio.Event()
        writer, cascade = factory(), factory()

        async def create_child():
            await acquire_model_definition_lock(writer, model_id)
            locked.set()
            await release.wait()
            if child_kind == "dimension":
                row = ConformedDimension(project_id=project_id, name="Concurrent dimension")
            elif child_kind == "program":
                row = ProjectCrossModelRecipe(project_id=project_id, name="Concurrent program", parameters=[], steps=[])
            else:
                row = UserAccessBinding(project_id=project_id, model_id=model_id, user_identity="author@example.test", role="modeler")
            writer.add(row)
            await writer.flush()  # The real project FK acquires KEY SHARE here.
            await writer.commit()

        async def remove_project():
            if operation == "delete":
                errors = await delete_project_cascade(cascade, project_id)
                assert errors == []
            else:
                await import_project({
                    "schema_version": 2, "export_format": "tessallite-project/v1",
                    "included_sections": ["conformed_dimensions", "cross_model_recipes", "access_bindings"],
                    "conformed_dimensions": [], "cross_model_recipes": [], "access_bindings": [],
                    "credentials_included": False,
                    "project": {"slug": slug, "display_name": "Replacement"}, "models": [],
                }, cascade, mode="replace")
            await cascade.commit()

        with guard_mode("strict"):
            author = asyncio.create_task(create_child())
            remover = None
            try:
                await asyncio.wait_for(locked.wait(), 5)
                waiter_pid = await cascade.scalar(text("SELECT pg_backend_pid()"))
                remover = asyncio.create_task(remove_project())
                async with factory() as observer:
                    async with asyncio.timeout(5):
                        while True:
                            assert not remover.done(), "cascade failed to serialize the author"
                            if await observer.scalar(text("SELECT cardinality(pg_blocking_pids(:pid)) > 0"), {"pid": waiter_pid}):
                                break
                            await asyncio.sleep(.01)
                release.set()
                await asyncio.wait_for(asyncio.gather(author, remover), 10)
                async with factory() as check:
                    assert await check.get(Model, model_id) is None
                    assert (await check.get(Project, project_id) is None) is (operation == "delete")
                    for cls in (ConformedDimension, ProjectCrossModelRecipe, UserAccessBinding):
                        assert not (await check.execute(select(cls).where(cls.project_id == project_id))).scalars().all()
            finally:
                release.set()
                for task in (author, remover):
                    if task is not None and not task.done():
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
                await writer.close()
                await cascade.close()


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
@pytest.mark.parametrize("same_project", [True, False])
async def test_empty_project_replace_serializes_binding_creation_per_project(tenant_schema_pool, same_project, monkeypatch):
    """Bug-9447: two real replacements cannot duplicate the importer grant."""
    from sqlalchemy.ext.asyncio import AsyncSession
    from shared.db.models import Project, UserAccessBinding
    from shared.model_snapshot.project_rehydrator import import_project
    from shared.auth import authority_fence

    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        ids = [uuid.uuid4(), uuid.uuid4()]
        slugs = ["empty_a", "empty_b"]
        async with factory() as seed:
            seed.add_all([Project(id=pid, slug=slug, display_name=slug) for pid, slug in zip(ids, slugs)])
            await seed.commit()
        read = asyncio.Event()
        release = asyncio.Event()
        waiter_seen = asyncio.Event()
        system_pids = {}
        real_lock = authority_fence.lock_system_authority

        async def observe_lock(db, **kwargs):
            name = asyncio.current_task().get_name()
            system_pids[name] = (await db.execute(text("SELECT pg_backend_pid()"))).scalar_one()
            if name == "replace-b":
                waiter_seen.set()
            await real_lock(db, **kwargs)

        monkeypatch.setattr(authority_fence, "lock_system_authority", observe_lock)

        class PausingSession(AsyncSession):
            async def execute(self, stmt, *args, **kwargs):
                result = await super().execute(stmt, *args, **kwargs)
                if getattr(stmt, "is_select", False) and any(
                    getattr(t, "name", None) == "user_access_bindings" for t in stmt.get_final_froms()
                ):
                    read.set()
                    await release.wait()
                return result

        def bundle(slug):
            return {"schema_version": 2, "export_format": "tessallite-project/v1",
                    "included_sections": [], "credentials_included": False,
                    "project": {"slug": slug, "display_name": slug}, "models": []}

        first = PausingSession(bind=factory.kw["bind"], expire_on_commit=False, info=factory.kw["info"])
        second = factory()
        # One importer's account serializes their own grants. Independent
        # projects are proved with an importer of their own.
        importers = {slugs[0]: "importer@example.test", slugs[1]: "other-importer@example.test"}

        async def replace(session, slug):
            result = await import_project(bundle(slug), session, mode="replace", actor=importers[slug])
            await session.commit()
            return result

        with guard_mode("strict"):
            task_a = asyncio.create_task(replace(first, slugs[0]), name="replace-a")
            task_b = None
            try:
                await asyncio.wait_for(read.wait(), 5)
                holder_pid = system_pids["replace-a"]
                task_b = asyncio.create_task(replace(second, slugs[0 if same_project else 1]), name="replace-b")
                await asyncio.wait_for(waiter_seen.wait(), 5)
                waiter_pid = system_pids["replace-b"]
                blocked = False
                async with factory() as observer:
                    async with asyncio.timeout(5):
                        while not task_b.done():
                            blocked = (await observer.execute(text(
                                "SELECT :holder = ANY(pg_blocking_pids(:waiter))"
                            ), {"holder": holder_pid, "waiter": waiter_pid})).scalar_one()
                            if blocked:
                                break
                release.set()
                results = await asyncio.wait_for(asyncio.gather(task_a, task_b), 10)
                assert results[0]["models_imported"] == results[1]["models_imported"] == 0
                async with factory() as check:
                    rows = (await check.execute(select(UserAccessBinding).where(
                        UserAccessBinding.user_identity.in_(importers.values())
                    ))).scalars().all()
                    assert len(rows) == (1 if same_project else 2)
                    assert {r.project_id for r in rows} == ({ids[0]} if same_project else set(ids))
                    assert all(r.role == "admin" and r.model_id is None for r in rows)
                assert blocked is same_project
            finally:
                release.set()
                for task in (task_a, task_b):
                    if task is not None and not task.done():
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
                await first.close()
                await second.close()



async def _seed_project(session) -> tuple[uuid.UUID, uuid.UUID]:
    """A project and one connection for it. Returns ``(project_id, connection_id)``."""
    from shared.db.models import Project, ProjectConnection
    from sqlalchemy.engine import make_url
    from shared.security.credential_crypto import encrypt_json

    endpoint = make_url(_DB_URL)
    project_id, connection_id = uuid.uuid4(), uuid.uuid4()
    session.add(
        Project(id=project_id, slug=f"p-{project_id.hex[:8]}", display_name="P")
    )
    await session.flush()
    session.add(
        ProjectConnection(
            id=connection_id,
            project_id=project_id,
            display_name="C",
            connection_type="postgresql",
            encrypted_credentials=encrypt_json({
                "host": endpoint.host, "port": endpoint.port or 5432, "database": endpoint.database,
                "user": endpoint.username, "password": endpoint.password,
            }),
            config={},
        )
    )
    await session.flush()
    return project_id, connection_id


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
@pytest.mark.parametrize(("kind", "cleanup_mode"), [
    (kind, mode)
    for kind in ("aggregate", "pocket", "named_query")
    for mode in ("immediate", "durable", "legacy", "target_move", "connection_move", "fallback_move")
] + [
    ("named_query", "connection_move_unbound"),
    ("named_query", "target_restore"),
    ("named_query", "connection_move_restore"),
    ("named_query", "connection_move_discard"),
    ("named_query", "target_move_mismatched"),
    ("aggregate", "target_move_unbound"),
    ("aggregate", "target_move_mismatched"),
    ("aggregate", "target_move_retired"),
    ("aggregate", "schema_move"),
])
async def test_internal_target_build_measure_and_retire_use_system_endpoint_defaults(
    monkeypatch, kind, cleanup_mode,
):
    """Bug-11842/13312: real target DDL/size/cleanup with encrypted credentials.

    The connection deliberately has no endpoint; only internal targets may
    use the persisted system defaults. ``legacy`` covers an outbox row with
    missing endpoint config. The worker performs real DDL after the injected
    temporary failures. Storage edits and fallback changes both leave the
    worker responsible for the original database.
    """
    from sqlalchemy.engine import make_url
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from shared.aggregate_table_ops import (
        drop_aggregate_physical_table, resolve_aggregate_physical_table,
    )
    from shared.artifact_target_binding import (
        apply_target_build_binding, capture_target_build_binding, freeze_target_execution_connection,
    )
    from shared.config.resolver import clear_cache
    from shared.connector_qualify import quote_table_ref
    from shared.db.models import (
        AggregateDefinition, AggregateLifecycleEvent, AuditEvent, DataTarget, NamedQueryArtifact,
        PhysicalCleanupTask, PocketDefinition, ProjectConnection, SystemSetting,
    )
    from shared.named_query.refresh import (
        drop_named_query_storage, resolve_named_query_physical_table,
    )
    from shared.physical_cleanup import drain_physical_cleanup_tasks, schedule_model_physical_cleanup
    from shared.pocket.budget import current_pocket_usage
    from shared.pocket.refresh import drop_pocket_storage, resolve_pocket_physical_table
    from shared.security.credential_crypto import encrypt_json
    from shared.source_executor import execute_source_ddl, execute_source_sql_scalar, table_storage_bytes
    from shared.source_pool import close_all_pools, reset_pool_manager_state
    from shared.tests.real_pg import registered_tenant_authority

    endpoint = make_url(_DB_URL)
    system_engine = create_async_engine(_DB_URL)
    system_factory = async_sessionmaker(system_engine, expire_on_commit=False)
    project_id = connection_id = None
    replacement = create_async_engine(endpoint.set(database="postgres"))
    replacement_schema = prior_database = None
    clear_cache()
    try:
        async with system_engine.begin() as connection:
            await connection.execute(text("CREATE SCHEMA IF NOT EXISTS tess_system"))
            await connection.run_sync(lambda c: SystemSetting.__table__.create(c, checkfirst=True))
        async with system_factory() as system:
            for key, value in {
                "source_db.fallback_host": endpoint.host,
                "source_db.fallback_port": endpoint.port or 5432,
                "source_db.fallback_database": endpoint.database,
            }.items():
                await system.merge(SystemSetting(key=key, value_json=value))
            await system.commit()
        # Physical build/drop changes the schema catalog, so use a fresh schema.
        async with (
            registered_tenant_authority(_DB_URL, monkeypatch) as tenant_id,
            _isolated_schema() as (factory, schema),
        ):
            async with factory() as session:
                session.info["tenant_id"] = tenant_id
                project_id, connection_id = await _seed_project(session)
                model_id, target_id, artifact_id, named_query_id, _run_id = await _seed_model_with_named_query(
                    session, project_id, connection_id, "target_defaults",
                )
                conn = await session.get(ProjectConnection, connection_id)
                conn.encrypted_credentials = encrypt_json({
                    "user": endpoint.username, "password": endpoint.password,
                })
                target = await session.get(DataTarget, target_id)
                target.config = {"schema": schema}
                table_name = f"internal_{kind}"
                if kind == "named_query":
                    artifact = await session.get(NamedQueryArtifact, artifact_id)
                    artifact.target_schema, artifact.physical_table_name = schema, table_name
                else:
                    values = dict(
                        model_id=model_id, target_id=target_id, target_schema=schema,
                        physical_table_name=table_name, status="fresh",
                    )
                    artifact = AggregateDefinition(**values, grain=[]) if kind == "aggregate" else PocketDefinition(
                        **values, defining_sql="SELECT id FROM orders",
                        query_fingerprint=uuid.uuid4().hex, predicate_set_hash=uuid.uuid4().hex,
                    )
                    session.add(artifact)
                build_binding = None
                if kind == "aggregate":
                    # Production aggregate builders capture before the write
                    # and persist this identity when the build succeeds.
                    build_binding = await capture_target_build_binding(
                        target, conn, tenant_session=session,
                    )
                if kind == "pocket":
                    apply_target_build_binding(artifact, await capture_target_build_binding(
                        target, conn, tenant_session=session,
                    ))
                if kind == "named_query":
                    await _record_named_query_build_location(session, artifact_id)
                await session.commit()

                if kind == "pocket":
                    from shared.model_snapshot.serialiser import snapshot_model
                    exported = await snapshot_model(model_id, session)
                    exported_pocket = next(p for p in exported["pockets"] if p["physical_table_name"] == table_name)
                    assert "built_for_storage_binding" not in exported_pocket

                # Use the same frozen target type as the existing build paths.
                build_conn = freeze_target_execution_connection(conn)
                table_ref = quote_table_ref("postgresql", f"{schema}.{table_name}")
                await execute_source_ddl(
                    build_conn, f"CREATE TABLE {table_ref} AS SELECT 7::integer AS id",
                    tenant_session=session,
                )
                if build_binding is not None:
                    apply_target_build_binding(artifact, build_binding, built_schema=schema)
                    await session.commit()
                assert await execute_source_sql_scalar(
                    build_conn, f"SELECT id FROM {table_ref}", tenant_session=session,
                ) == 7
                if kind == "named_query":
                    resolved = await resolve_named_query_physical_table(artifact, model_id, session)
                else:
                    resolver = resolve_aggregate_physical_table if kind == "aggregate" else resolve_pocket_physical_table
                    resolved = await resolver(artifact, session)
                assert resolved is not None
                size = await table_storage_bytes(resolved[0], schema, table_name, tenant_session=session)
                assert size is not None and size > 0
                if kind == "pocket":
                    assert artifact.storage_bytes is None
                    assert await current_pocket_usage(model_id, session) == size

                if cleanup_mode == "schema_move":
                    from types import SimpleNamespace
                    from unittest.mock import AsyncMock

                    from fastapi import HTTPException
                    from shared.db.models import AggregateRefreshPolicy
                    from shared.schemas.pydantic_models import AggregateDefinitionUpdate
                    from src.api import aggregates

                    destination = f"{schema}_new"
                    sentinel = quote_table_ref("postgresql", f"{destination}.{table_name}")
                    agg_id = artifact.id
                    policy = AggregateRefreshPolicy(
                        aggregate_definition_id=agg_id, cron_expression="0 3 * * *", is_enabled=True,
                    )
                    session.add(policy)
                    await session.commit()
                    policy_id = policy.id
                    original = artifact.built_for_storage_binding
                    user = SimpleNamespace(tenant_id=tenant_id, email="admin@example.test")

                    async def tenant_db(_):
                        yield session

                    monkeypatch.setattr(aggregates, "get_tenant_db", tenant_db)
                    change = AggregateDefinitionUpdate(target_schema=destination)
                    from shared.aggregate_refresh_lock import acquire_refresh_lock

                    async with factory() as building:
                        assert await acquire_refresh_lock(building, agg_id)
                        with pytest.raises(HTTPException) as busy:
                            await aggregates.update_aggregate(project_id, model_id, agg_id, change, user)
                        assert busy.value.status_code == 409 and "refreshing" in busy.value.detail
                        await session.rollback()
                    await session.refresh(artifact)
                    artifact.built_for_storage_binding = None
                    await session.flush()
                    with pytest.raises(HTTPException) as refused:
                        await aggregates.update_aggregate(project_id, model_id, agg_id, change, user)
                    assert refused.value.status_code == 409
                    await session.rollback()
                    async with factory() as reader:
                        saved = await reader.get(AggregateDefinition, agg_id)
                        assert saved.built_for_storage_binding == original
                        assert (saved.target_schema, saved.physical_table_name) == (schema, table_name)
                        assert await reader.scalar(select(PhysicalCleanupTask)) is None

                    async with system_engine.begin() as other:
                        await other.execute(text(f'CREATE SCHEMA "{destination}"'))
                        await other.execute(text(f'CREATE TABLE {sentinel} AS SELECT 99 AS id'))
                    try:
                        with monkeypatch.context() as failure:
                            failure.setattr("shared.physical_cleanup.execute_source_ddl",
                                            AsyncMock(side_effect=OSError("storage unavailable")))
                            await aggregates.update_aggregate(project_id, model_id, agg_id, change, user)
                        async with factory(info={"tenant_id": tenant_id}) as reader:
                            saved = await reader.get(AggregateDefinition, agg_id)
                            assert saved.target_schema == destination and saved.physical_table_name != table_name
                            assert saved.built_for_storage_binding == {}
                            assert saved.is_stale and saved.last_refreshed_at is None
                            retained = await reader.get(AggregateRefreshPolicy, policy_id)
                            assert retained.is_enabled and retained.cron_expression == "0 3 * * *"
                            task = (await reader.scalars(select(PhysicalCleanupTask))).one()
                            assert (task.target_schema, task.qualified_table_name) == (schema, f"{schema}.{table_name}")
                            assert task.status == "failed" and task.next_attempt_at is not None
                            await _make_failed_cleanup_tasks_due(reader)
                            assert await drain_physical_cleanup_tasks(reader, raise_on_error=True) == 1
                            assert task.status == "succeeded"
                        async with system_engine.connect() as other:
                            assert await other.scalar(text(f"SELECT id FROM {sentinel}")) == 99
                    finally:
                        async with system_engine.begin() as other:
                            await other.execute(text(f'DROP SCHEMA "{destination}" CASCADE'))
                elif cleanup_mode.startswith(("target_move", "connection_move")) or cleanup_mode == "target_restore":
                    from datetime import datetime, timezone
                    from types import SimpleNamespace
                    from unittest.mock import AsyncMock

                    from fastapi import HTTPException
                    from shared.schemas.pydantic_models import ConnectionUpdate, DataTargetUpdate
                    from src.api import connections, targets

                    async with replacement.begin() as other:
                        await other.execute(text(f'CREATE SCHEMA "{schema}"'))
                        replacement_schema = schema
                        await other.execute(text(f'CREATE TABLE {table_ref} AS SELECT 99 AS id'))
                    user = SimpleNamespace(tenant_id=tenant_id, email="admin@example.test")

                    async def tenant_session(_):
                        yield session

                    if kind == "named_query" and cleanup_mode == "connection_move":
                        from shared.artifact_target_binding import invalidate_artifacts_for_model

                        await invalidate_artifacts_for_model(session, model_id, reason="Source changed.")
                        await session.commit()
                        await session.refresh(artifact)
                        assert artifact.row_manifest is None
                        assert artifact.active_refresh_run_id is None

                    if cleanup_mode.startswith("target_move") or cleanup_mode == "target_restore":
                        new_connection = ProjectConnection(
                            project_id=project_id, display_name="Replacement", connection_type="postgresql",
                            encrypted_credentials=conn.encrypted_credentials,
                            config={"database": "postgres"},
                        )
                        session.add(new_connection)
                        await session.commit()
                        if cleanup_mode.startswith("target_move"):
                            monkeypatch.setattr(targets, "get_tenant_db", tenant_session)
                            update_target = DataTargetUpdate(project_connection_id=new_connection.id)
                            if kind == "named_query" and cleanup_mode == "target_move_mismatched":
                                from shared.named_query.refresh import recorded_named_query_build_binding

                                # The recorded build names another connection, so the
                                # table at the old address is not provably this one.
                                artifact.last_refresh_at = datetime.now(timezone.utc)
                                artifact.row_manifest = {**artifact.row_manifest, "target_binding": {
                                    **artifact.row_manifest["target_binding"],
                                    "project_connection_id": str(new_connection.id),
                                }}
                                await session.commit()
                                await targets.update_target(project_id, model_id, target_id, update_target, user)
                                async with factory() as reader:
                                    reader.info["tenant_id"] = tenant_id
                                    moved = await reader.get(NamedQueryArtifact, artifact_id)
                                    saved_target = await reader.get(DataTarget, target_id)
                                    assert saved_target.project_connection_id == new_connection.id
                                    assert moved.physical_table_name != table_name
                                    assert recorded_named_query_build_binding(moved) is None
                                    # Move back before any refresh. Only the original
                                    # generation should require administrator action.
                                    await targets.update_target(
                                        project_id, model_id, target_id,
                                        DataTargetUpdate(project_connection_id=connection_id), user,
                                    )
                                    allocated_name = moved.physical_table_name
                                    await reader.refresh(moved)
                                    assert moved.physical_table_name == allocated_name
                                    assert (await reader.scalars(select(PhysicalCleanupTask))).first() is None
                                    audit = (await reader.scalars(select(AuditEvent).where(
                                        AuditEvent.action == "named_query.manual_cleanup_required",
                                    ))).one()
                                    record, = audit.detail["manual_cleanup_named_queries"]
                                    assert (record["target_schema"], record["physical_table_name"]) == (
                                        schema, table_name,
                                    )
                                    assert record["recorded_target_binding"]["project_connection_id"] == str(
                                        new_connection.id
                                    )
                                async with system_engine.connect() as original:
                                    assert await original.scalar(text(f"SELECT id FROM {table_ref}")) == 7
                                async with replacement.connect() as other:
                                    assert await other.scalar(text(f"SELECT id FROM {table_ref}")) == 99
                                return
                            if cleanup_mode in {"target_move_unbound", "target_move_mismatched"}:
                                if cleanup_mode == "target_move_unbound":
                                    artifact.built_for_storage_binding = None
                                else:
                                    artifact.built_for_storage_binding = {
                                        **artifact.built_for_storage_binding,
                                        "project_connection_id": str(new_connection.id),
                                    }
                                original_id = artifact.id
                                original_binding = artifact.built_for_storage_binding
                                await session.commit()
                                with pytest.raises(HTTPException) as error:
                                    await targets.update_target(project_id, model_id, target_id, update_target, user)
                                assert error.value.status_code == 409
                                await session.rollback()
                                async with factory() as reader:
                                    reader.info["tenant_id"] = tenant_id
                                    original = await reader.get(AggregateDefinition, original_id)
                                    saved_target = await reader.get(DataTarget, target_id)
                                    assert saved_target.project_connection_id == connection_id
                                    assert original.physical_table_name == table_name
                                    assert original.target_schema == schema
                                    assert original.built_for_storage_binding == original_binding
                                    assert (await reader.scalars(select(PhysicalCleanupTask))).first() is None
                                    original.status = "retired"
                                    original.retired_at = datetime.now(timezone.utc)
                                    await reader.commit()
                                    assert not await drop_aggregate_physical_table(original, reader)
                                    assert original.physical_table_purged_at is None
                                    assert original.physical_table_manual_cleanup_at is not None
                                    audit = (await reader.scalars(select(AuditEvent).where(
                                        AuditEvent.action == "aggregate.manual_cleanup_required",
                                    ))).one()
                                    assert audit.detail["manual_cleanup_aggregates"][0]["physical_table_name"] == table_name
                                await targets.update_target(project_id, model_id, target_id, update_target, user)
                                async with factory() as reader:
                                    retained = await reader.get(AggregateDefinition, original_id)
                                    assert retained.physical_table_name == table_name
                                    assert retained.built_for_storage_binding == original_binding
                                    assert retained.physical_table_purged_at is None
                                    assert (await reader.scalars(select(PhysicalCleanupTask))).first() is None
                                async with system_engine.connect() as original:
                                    assert await original.scalar(text(f"SELECT id FROM {table_ref}")) == 7
                                async with replacement.connect() as other:
                                    assert await other.scalar(text(f"SELECT id FROM {table_ref}")) == 99
                                return
                            if cleanup_mode == "target_move_retired":
                                artifact.status = "retired"
                                artifact.retired_at = datetime.now(timezone.utc)
                                await session.commit()
                                with monkeypatch.context() as unavailable:
                                    unavailable.setattr(
                                        "shared.aggregate_table_ops.execute_source_ddl",
                                        AsyncMock(side_effect=ConnectionError("Storage temporarily unavailable")),
                                    )
                                    assert not await drop_aggregate_physical_table(artifact, session)
                                assert artifact.physical_table_purged_at is None
                            await targets.update_target(
                                project_id, model_id, target_id, update_target, user,
                            )
                        else:
                            from shared.model_snapshot.rehydrator import RehydrationMode, rehydrate_into_live
                            from shared.model_snapshot.serialiser import snapshot_model

                            snapshot = await snapshot_model(model_id, session)
                            snapshot["data_targets"][0]["project_connection_id"] = str(new_connection.id)
                            await acquire_model_definition_lock(session, model_id)
                            await rehydrate_into_live(
                                model_id, snapshot, session, mode=RehydrationMode.RESTORE,
                                restore_governance=False, preserve_aggregates=True,
                                preserve_pockets=True, preserve_named_query_runtime=True,
                            )
                            await session.commit()
                            # Restore upserts the target row in SQL, so read the
                            # committed row as a later request does.
                            async with factory() as reader:
                                restored_target = await reader.get(DataTarget, target_id)
                                assert restored_target.project_connection_id == new_connection.id
                            # The query survives restore under the same ID. Its
                            # incompatible artifact is recreated with a new ID.
                            artifact = (await session.scalars(
                                select(NamedQueryArtifact).where(
                                    NamedQueryArtifact.named_query_id == named_query_id,
                                ).execution_options(populate_existing=True),
                            )).one()
                            assert artifact.target_id == target_id
                            assert artifact.target_schema is None
                            assert artifact.row_manifest is None
                            assert artifact.active_refresh_run_id is None
                    else:
                        @asynccontextmanager
                        async def calendar_session():
                            async with factory() as fence:
                                yield fence

                        monkeypatch.setattr(connections, "get_tenant_db", tenant_session)
                        monkeypatch.setattr(connections, "calendar_storage_guard_db", calendar_session)
                        monkeypatch.setattr(connections, "enforce_demo_source_locked", AsyncMock())
                        monkeypatch.setattr(connections, "_evict_query_router_cache", AsyncMock())
                        restore_after_move = cleanup_mode in ("connection_move_restore", "connection_move_discard")
                        if restore_after_move:
                            from shared.model_snapshot.serialiser import snapshot_model

                            historical = await snapshot_model(model_id, session)
                            assert historical["named_queries"][0]["artifact"]["physical_table_name"] == table_name
                        change = ConnectionUpdate(config={"database": "postgres"})
                        if restore_after_move:
                            # The replacement also serves as the source. Source
                            # connections require their own network address.
                            change = ConnectionUpdate(
                                config={"database": "postgres"},
                                credentials={"host": endpoint.host, "port": endpoint.port or 5432,
                                             "database": "postgres"},
                            )
                        if cleanup_mode == "connection_move_unbound":
                            # The previous table is in a database whose quoted
                            # name contains "@"; the stored credentials name it
                            # over an older database name in the plain config.
                            prior_database = f"warehouse@east_{uuid.uuid4().hex[:8]}"
                            await _run_as_owner(endpoint, f'CREATE DATABASE "{prior_database}"')
                            prior = create_async_engine(endpoint.set(database=prior_database))
                            try:
                                async with prior.begin() as previous:
                                    await previous.execute(text(f'CREATE SCHEMA "{schema}"'))
                                    await previous.execute(text(f"CREATE TABLE {table_ref} AS SELECT 7 AS id"))
                            finally:
                                await prior.dispose()
                            change = ConnectionUpdate(
                                config={"database": "postgres"}, credentials={"database": "postgres"},
                            )
                            artifact.last_refresh_at = datetime.now(timezone.utc)
                            artifact.row_manifest = None
                            conn.config = {"database": endpoint.database}
                            conn.encrypted_credentials = encrypt_json({
                                "host": endpoint.host, "port": endpoint.port or 5432, "database": prior_database,
                                "user": endpoint.username, "password": endpoint.password,
                                "access_token": "private-test-token",
                            })
                            await session.commit()
                            with monkeypatch.context() as failure:
                                failure.setattr(
                                    "shared.audit.logger.audit_required",
                                    AsyncMock(side_effect=RuntimeError("audit unavailable")),
                                )
                                with pytest.raises(RuntimeError, match="audit unavailable"):
                                    await connections.update_connection(project_id, connection_id, change, user)
                            await session.rollback()
                            async with factory() as reader:
                                saved = await reader.get(ProjectConnection, connection_id)
                                retained = await reader.get(NamedQueryArtifact, artifact_id)
                                assert saved.config["database"] == endpoint.database
                                assert retained.physical_table_name == table_name
                                assert retained.last_refresh_at and retained.active_refresh_run_id == _run_id
                        await connections.update_connection(project_id, connection_id, change, user)
                        if restore_after_move:
                            from shared.model_snapshot.rehydrator import RehydrationMode, rehydrate_into_live

                            discard = cleanup_mode == "connection_move_discard"
                            async with factory(info={"tenant_id": tenant_id}) as worker:
                                moved = await worker.get(NamedQueryArtifact, artifact_id)
                                assert moved.physical_table_name != table_name
                                if discard:
                                    # A prior restore left the same name on a stale row.
                                    # Refuse the DROP until publication changes that name.
                                    moved.physical_table_name = table_name
                                    await worker.commit()
                                    assert await drain_physical_cleanup_tasks(worker) == 1
                                else:
                                    with monkeypatch.context() as failure:
                                        failure.setattr("shared.physical_cleanup.execute_source_ddl",
                                                        AsyncMock(side_effect=OSError("storage unavailable")))
                                        assert await drain_physical_cleanup_tasks(worker) == 1
                                before_restore = moved.physical_table_name
                                task = (await worker.scalars(select(PhysicalCleanupTask))).one()
                                assert task.status == "failed" and task.next_attempt_at is not None
                                task_id = task.id
                            async with system_engine.connect() as original:
                                assert await original.scalar(text(f"SELECT id FROM {table_ref}")) == 7

                            async def restore(db):
                                await acquire_model_definition_lock(db, model_id)
                                await rehydrate_into_live(
                                    model_id, historical, db, mode=RehydrationMode.RESTORE,
                                    restore_governance=False, preserve_aggregates=True,
                                    preserve_pockets=True, preserve_named_query_runtime=discard,
                                )

                            if not discard:
                                async with factory(info={"tenant_id": tenant_id}) as trial:
                                    await restore(trial)
                                    await trial.rollback()
                            async with factory(info={"tenant_id": tenant_id}) as writer:
                                live = await writer.get(NamedQueryArtifact, artifact_id)
                                assert live.physical_table_name == before_restore
                                assert (await writer.get(PhysicalCleanupTask, task_id)).status == "failed"
                                await restore(writer)
                                await writer.commit()
                            async with factory(info={"tenant_id": tenant_id}) as reader:
                                restored = (await reader.scalars(select(NamedQueryArtifact).where(
                                    NamedQueryArtifact.named_query_id == named_query_id,
                                ))).one()
                                restored_id = restored.id
                                assert restored.physical_table_name != table_name and restored.target_schema is None
                                assert restored.status == "stale" and restored.row_manifest is None
                                assert restored.active_refresh_run_id is None
                                task = await reader.get(PhysicalCleanupTask, task_id)
                                assert task.status == "failed" and task.next_attempt_at is not None
                                await _make_failed_cleanup_tasks_due(reader)
                                assert await drain_physical_cleanup_tasks(reader, raise_on_error=True) == 1
                                assert task.status == "succeeded" and task.attempts == 2
                                await _refresh_moved_query(
                                    reader, monkeypatch, model_id, named_query_id, connection_id, schema, table_ref,
                                )
                            async with factory() as reader:
                                published = await reader.get(NamedQueryArtifact, restored_id)
                                assert published.status == "fresh" and published.physical_table_name != table_name
                                fresh = quote_table_ref("postgresql", f"{schema}.{published.physical_table_name}")
                            async with replacement.connect() as other:
                                assert await other.scalar(text(f"SELECT id FROM {fresh}")) == 99
                                assert await other.scalar(text(f"SELECT id FROM {table_ref}")) == 99
                            async with system_engine.connect() as original:
                                assert await original.scalar(text(f"SELECT to_regclass('{schema}.{table_name}')")) is None
                            return
                        if cleanup_mode == "connection_move_unbound":
                            async with factory(info={"tenant_id": tenant_id}) as reader:
                                saved = await reader.get(ProjectConnection, connection_id)
                                moved = await reader.get(NamedQueryArtifact, artifact_id)
                                assert saved.config["database"] == "postgres"
                                assert moved.physical_table_name != table_name
                                assert moved.last_refresh_at is None and moved.active_refresh_run_id is None
                                assert await reader.scalar(select(PhysicalCleanupTask)) is None
                                audit = (await reader.scalars(select(AuditEvent).where(
                                    AuditEvent.action == "named_query.manual_cleanup_required",
                                ))).one()
                                record, = audit.detail["manual_cleanup_named_queries"]
                                assert record["recorded_target_binding"] is None
                                assert (record["target_schema"], record["physical_table_name"]) == (schema, table_name)
                                assert record["previous_configuration"] == {
                                    "project_connection_id": str(connection_id), "connection_type": "postgresql",
                                    "verified_build_location": False,
                                    "address": {"host": endpoint.host, "port": endpoint.port or 5432,
                                                "database": prior_database},
                                }
                                assert "private-test-token" not in str(audit.detail)
                                assert "password" not in str(audit.detail)
                                allocated = moved.physical_table_name
                                await _refresh_moved_query(
                                    reader, monkeypatch, model_id, named_query_id, connection_id, schema, table_ref,
                                )
                            async with factory() as reader:
                                published = await reader.get(NamedQueryArtifact, artifact_id)
                                assert published.status == "fresh"
                                assert published.physical_table_name not in (table_name, allocated)
                                fresh = quote_table_ref("postgresql", f"{schema}.{published.physical_table_name}")
                            prior = create_async_engine(endpoint.set(database=prior_database))
                            try:
                                async with prior.connect() as original:
                                    assert await original.scalar(text(f"SELECT id FROM {table_ref}")) == 7
                            finally:
                                await prior.dispose()
                            async with replacement.connect() as other:
                                assert await other.scalar(text(f"SELECT id FROM {fresh}")) == 99
                            return

                    await session.refresh(artifact)
                    expected_status = "pending" if kind == "aggregate" else "stale"
                    if cleanup_mode == "target_move_retired":
                        expected_status = "retired"
                    assert artifact.status == expected_status
                    assert artifact.physical_table_name != table_name
                    if kind == "pocket":
                        # The old table already has a durable owner independent
                        # of this metadata. Delete must succeed before the DROP.
                        await drop_pocket_storage(artifact, session)
                        await session.delete(artifact)
                        await session.commit()
                    async with factory() as worker:
                        worker.info["tenant_id"] = tenant_id
                        task = (await worker.scalars(select(PhysicalCleanupTask))).one()
                        assert task.status == "pending"
                        assert await drain_physical_cleanup_tasks(worker, raise_on_error=True) == 1
                        assert task.status == "succeeded"
                        if cleanup_mode == "target_move_retired":
                            retired = await worker.get(AggregateDefinition, artifact.id)
                            assert retired.physical_table_purged_at is not None
                            assert await drain_physical_cleanup_tasks(worker) == 0
                            assert not await drop_aggregate_physical_table(retired, worker)
                            event = (await worker.scalars(select(AggregateLifecycleEvent).where(
                                AggregateLifecycleEvent.aggregate_id == artifact.id,
                                AggregateLifecycleEvent.event_type == "purged",
                            ))).one()
                            assert event.payload["table"] == table_name
                    async with replacement.connect() as other:
                        assert await other.scalar(text(f'SELECT id FROM {table_ref}')) == 99
                elif cleanup_mode in {"durable", "legacy", "fallback_move"}:
                    async def move_default():
                        async with system_factory() as system:
                            await system.merge(SystemSetting(key="source_db.fallback_database", value_json="postgres"))
                            await system.commit()
                        clear_cache()

                    if cleanup_mode == "fallback_move":
                        await move_default()
                    if kind == "pocket" and cleanup_mode == "durable":
                        import shared.pocket.refresh as pocket_refresh
                        real_resolver = pocket_refresh.resolve_pocket_physical_table

                        async def repoint_after_identity_check(*args, **kwargs):
                            resolved = await real_resolver(*args, **kwargs)
                            await move_default()
                            return resolved

                        monkeypatch.setattr(pocket_refresh, "resolve_pocket_physical_table", repoint_after_identity_check)
                    if cleanup_mode == "fallback_move":
                        from shared.db.models import Model

                        assert await delete_model_cascade(session, model_id) == []
                        ids = list(await session.scalars(select(PhysicalCleanupTask.id)))
                        assert len(ids) == 1
                    else:
                        ids = await schedule_model_physical_cleanup(
                            session, model_id=model_id,
                            aggregate_definitions=[artifact] if kind == "aggregate" else [],
                            pocket_definitions=[artifact] if kind == "pocket" else [],
                            named_query_artifacts=[artifact] if kind == "named_query" else [],
                            requested_by="integration",
                        )
                    await session.commit()
                    if cleanup_mode == "fallback_move":
                        async with factory() as reader:
                            assert await reader.get(Model, model_id) is None
                    async with replacement.begin() as other:
                        await other.execute(text(f'CREATE SCHEMA "{schema}"'))
                        replacement_schema = schema
                        await other.execute(text(f'CREATE TABLE {table_ref} AS SELECT 99 AS id'))
                    if cleanup_mode == "legacy":
                        task = await session.get(PhysicalCleanupTask, ids[0])
                        task.connection_config = {}
                        await session.commit()
                    if cleanup_mode != "fallback_move":
                        await move_default()
                    # Reload detached outbox identity, as a later worker does.
                    async with factory() as worker:
                        worker.info["tenant_id"] = session.info["tenant_id"]
                        if cleanup_mode == "fallback_move":
                            from unittest.mock import AsyncMock

                            task = await worker.get(PhysicalCleanupTask, ids[0])
                            assert task.connection_config["database"] == endpoint.database
                            with monkeypatch.context() as unavailable:
                                unavailable.setattr(
                                    "shared.physical_cleanup.execute_source_ddl",
                                    AsyncMock(side_effect=ConnectionError("Storage temporarily unavailable")),
                                )
                                assert await drain_physical_cleanup_tasks(worker, task_ids=ids) == 1
                            assert task.status == "failed"
                            assert task.next_attempt_at is not None
                            async with system_engine.connect() as original:
                                assert await original.scalar(text(f"SELECT id FROM {table_ref}")) == 7
                            async with replacement.connect() as other:
                                assert await other.scalar(text(f"SELECT id FROM {table_ref}")) == 99
                            await _make_failed_cleanup_tasks_due(worker)
                        assert await drain_physical_cleanup_tasks(
                            worker, task_ids=None if cleanup_mode == "fallback_move" else ids,
                            raise_on_error=True,
                        ) == 1
                        task = await worker.get(PhysicalCleanupTask, ids[0])
                        if cleanup_mode == "legacy":
                            assert task.status == "failed" and task.next_attempt_at is None
                            async with system_engine.connect() as original:
                                assert await original.scalar(text(f'SELECT id FROM {table_ref}')) == 7
                            # Reconcile the original address before an explicit re-drive.
                            task.connection_config = {"host": endpoint.host, "port": endpoint.port or 5432,
                                                      "database": endpoint.database}
                            await worker.commit()
                            assert await drain_physical_cleanup_tasks(worker, task_ids=ids, raise_on_error=True) == 1
                        assert task.status == "succeeded"
                        assert task.attempts == (2 if cleanup_mode in {"legacy", "fallback_move"} else 1)
                        async with replacement.connect() as other:
                            assert await other.scalar(text(f'SELECT id FROM {table_ref}')) == 99
                elif kind == "aggregate":
                    assert await drop_aggregate_physical_table(artifact, session)
                    assert artifact.physical_table_purged_at is not None
                elif kind == "pocket":
                    await drop_pocket_storage(artifact, session)
                    assert artifact.target_schema is None
                else:
                    await drop_named_query_storage(artifact, session)
                async with system_engine.connect() as original:
                    assert await original.scalar(text(f"SELECT to_regclass('{schema}.{table_name}') IS NULL")) is True
    finally:
        if replacement_schema is not None:
            async with replacement.begin() as other:
                await other.execute(text(f'DROP SCHEMA "{replacement_schema}" CASCADE'))
        await replacement.dispose()
        clear_cache()
        # Bug-11866: use the tracked cleanup owner after the unused per-pool
        # API was retired; reset the test process for the next parameter case.
        try:
            await close_all_pools()
        finally:
            reset_pool_manager_state()
            await system_engine.dispose()
            if prior_database is not None:
                await _run_as_owner(endpoint, f'DROP DATABASE IF EXISTS "{prior_database}" WITH (FORCE)')


async def _run_as_owner(endpoint, statement: str) -> None:
    """Run a database-level statement, which cannot run inside a transaction."""
    from sqlalchemy.ext.asyncio import create_async_engine

    owner = create_async_engine(endpoint.set(database="postgres"), isolation_level="AUTOCOMMIT")
    try:
        async with owner.connect() as connection:
            await connection.execute(text(statement))
    finally:
        await owner.dispose()


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
@pytest.mark.parametrize("delete_kind", ["pocket", "model"])
async def test_reseeded_built_pocket_can_be_deleted_before_refresh(monkeypatch, delete_kind):
    from unittest.mock import AsyncMock
    from sqlalchemy.engine import make_url
    from shared.db.models import DataTarget, Model, PhysicalCleanupTask, PocketDefinition, ProjectConnection
    from shared.model_snapshot.rehydrator import _insert_pockets
    from shared.pocket.refresh import drop_pocket_storage
    from shared.security.credential_crypto import encrypt_json

    ddl = AsyncMock(side_effect=AssertionError("An imported destination has no physical table"))
    monkeypatch.setattr("shared.pocket.refresh.execute_source_ddl", ddl)
    monkeypatch.setattr("shared.physical_cleanup.execute_source_ddl", ddl)
    async with _isolated_schema() as (factory, schema):
        async with factory() as db:
            project_id, connection_id = await _seed_project(db)
            endpoint = make_url(_DB_URL)
            connection = await db.get(ProjectConnection, connection_id)
            connection.encrypted_credentials = encrypt_json({
                "host": endpoint.host, "port": endpoint.port or 5432, "database": endpoint.database,
                "user": endpoint.username, "password": endpoint.password,
            })
            model_id, target_id, pocket_id = (uuid.uuid4() for _ in range(3))
            db.add(Model(id=model_id, project_id=project_id, slug="imported", display_name="Imported", seed="destination"))
            await db.flush()
            await acquire_model_definition_lock(db, model_id)
            db.add(DataTarget(id=target_id, model_id=model_id, project_connection_id=connection_id,
                              target_type="postgresql", display_name="Target", config={"schema": schema}))
            await db.flush()
            await _insert_pockets(model_id, {"pockets": [{
                "id": str(pocket_id), "target_id": str(target_id), "physical_table_name": "pocket_source_slice",
                "defining_sql": "SELECT * FROM imported", "query_fingerprint": "imported",
                "predicate_set_hash": "imported", "target_schema": "source_storage",
                "status": "fresh", "row_count": 7, "storage_bytes": 8192,
                "row_manifest": {"target_binding": {"target_id": "source-storage"}},
                "built_for_storage_binding": {"target_id": "source-storage"},
            }]}, db, force_stale=True, reseed="destination")
            await db.commit()
            pocket = await db.get(PocketDefinition, pocket_id)
            if delete_kind == "pocket":
                await drop_pocket_storage(pocket, db)
                await db.delete(pocket)
            else:
                assert await delete_model_cascade(db, model_id) == []
            await db.commit()
        async with factory() as observer:
            assert await observer.get(PocketDefinition, pocket_id) is None
            assert (await observer.get(Model, model_id) is None) is (delete_kind == "model")
            assert not list((await observer.scalars(select(PhysicalCleanupTask))).all())
            ddl.assert_not_awaited()


async def _seed_model_with_children(
    session, project_id: uuid.UUID, connection_id: uuid.UUID
) -> tuple[uuid.UUID, uuid.UUID]:
    """One model with the real FK chain the cascade walks, through the ORM.

    Returns ``(model_id, join_id)``. ``joins`` is the table migration 0194
    orders against, so a join row is what makes the ordering assertions mean
    anything; ``model_tables``/``data_sources`` exist because ``joins`` cannot.
    """
    from shared.db.models import (
        DataSource,
        Join,
        Measure,
        Model,
        ModelColumn,
        ModelTable,
    )

    model_id, source_id, join_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    left_id, right_id = uuid.uuid4(), uuid.uuid4()
    left_col, right_col = uuid.uuid4(), uuid.uuid4()
    session.add(
        Model(
            id=model_id,
            project_id=project_id,
            slug=f"m-{model_id.hex[:8]}",
            display_name="M",
            seed=uuid.uuid4().hex,
        )
    )
    await session.flush()
    session.add(
        DataSource(
            id=source_id,
            model_id=model_id,
            project_connection_id=connection_id,
            source_type="postgresql",
            display_name="S",
            config={},
        )
    )
    await session.flush()
    for tid, ttype, name in ((left_id, "fact", "fact"), (right_id, "dim_detail", "dim")):
        session.add(
            ModelTable(
                id=tid,
                model_id=model_id,
                source_id=source_id,
                table_type=ttype,
                physical_name=name,
                alias=f"{name}_{tid.hex[:6]}",
                display_name=name,
            )
        )
    await session.flush()
    for cid, tid in ((left_col, left_id), (right_col, right_id)):
        session.add(
            ModelColumn(
                id=cid, model_table_id=tid, column_name="k", data_type="integer"
            )
        )
    await session.flush()
    session.add(
        Join(
            id=join_id,
            model_id=model_id,
            left_table_id=left_id,
            right_table_id=right_id,
            left_column_id=left_col,
            right_column_id=right_col,
            join_type="inner",
        )
    )
    session.add(Measure(id=uuid.uuid4(), model_id=model_id, name="m1"))
    await session.flush()
    return model_id, join_id


async def _seed_model_with_named_query(
    session, project_id: uuid.UUID, connection_id: uuid.UUID, suffix: str,
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID]:
    """Seed the real NQ -> artifact/run/policy -> target FK chain.

    The resolver is intentionally exercised against real tenant metadata; the
    target-side PostgreSQL table does not need to exist because the cascade
    only persists the detached cleanup outbox.
    """
    from shared.db.models import (
        DataTarget,
        Model,
        NamedQuery,
        NamedQueryArtifact,
        NamedQueryRefreshPolicy,
        NamedQueryRefreshRun,
    )

    model_id = uuid.uuid4()
    target_id, named_query_id = uuid.uuid4(), uuid.uuid4()
    run_id, artifact_id, policy_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    session.add(
        Model(
            id=model_id,
            project_id=project_id,
            slug=f"nq-model-{suffix}-{model_id.hex[:8]}",
            display_name=f"NQ Model {suffix}",
            seed=uuid.uuid4().hex,
        )
    )
    await session.flush()
    await acquire_model_definition_lock(session, model_id)
    session.add(
        DataTarget(
            id=target_id,
            model_id=model_id,
            project_connection_id=connection_id,
            target_type="postgresql",
            display_name=f"NQ Target {suffix}",
            config={"schema": "analytics"},
        )
    )
    await session.flush()
    session.add(
        NamedQuery(
            id=named_query_id,
            model_id=model_id,
            name=f"orders_{suffix}",
            display_name=f"Orders {suffix}",
            definition_sql="SELECT * FROM orders",
            output_columns=[{"name": "id", "type": "number"}],
            shape="projection",
            certification_status="draft",
        )
    )
    await session.flush()
    session.add(
        NamedQueryRefreshRun(
            id=run_id,
            named_query_id=named_query_id,
            refresh_mode="full",
            status="completed",
            triggered_by="integration",
        )
    )
    session.add(
        NamedQueryRefreshPolicy(
            id=policy_id,
            named_query_id=named_query_id,
            cron_expression="0 * * * *",
            is_enabled=True,
        )
    )
    await session.flush()
    session.add(
        NamedQueryArtifact(
            id=artifact_id,
            named_query_id=named_query_id,
            target_id=target_id,
            physical_table_name=f"nq_{suffix}_result",
            target_schema="analytics",
            status="fresh",
            active_refresh_run_id=run_id,
            row_count=1,
        )
    )
    await session.flush()
    return model_id, target_id, artifact_id, named_query_id, run_id


async def _refresh_moved_query(db, monkeypatch, model_id, query_id, connection_id, schema, table_ref):
    """Use the replacement database as both source and target for a real refresh."""
    from unittest.mock import AsyncMock

    from shared.db.models import DataSource, Model, ModelTable, ModelVersion
    from shared.named_query import refresh

    await acquire_model_definition_lock(db, model_id)
    source = DataSource(
        model_id=model_id, project_connection_id=connection_id, source_type="postgresql",
        display_name="orders", default_schema=schema, config={},
    )
    version = ModelVersion(
        model_id=model_id, version_number=1, created_by="modeler",
        snapshot_json={"named_queries": [{
            "id": str(query_id), "name": "orders_target_defaults",
            "definition_sql": "SELECT id FROM orders", "row_cap": 10,
        }]},
    )
    db.add_all([source, version])
    await db.flush()
    db.add(ModelTable(
        model_id=model_id, source_id=source.id, table_type="fact", alias="orders",
        physical_name=f"{schema}.internal_named_query", display_name="orders",
    ))
    model = await db.get(Model, model_id)
    model.deployed_version_id = version.id
    await db.commit()
    monkeypatch.setattr(refresh, "_validate_definition_via_router", AsyncMock(return_value=None))
    monkeypatch.setattr(refresh, "_get_rewritten_sql", AsyncMock(return_value=f"SELECT id FROM {table_ref}"))
    run = await refresh.refresh_named_query_artifact(query_id, db)
    assert run.status == "completed", run.error_message


async def _record_named_query_build_location(session, artifact_id: uuid.UUID) -> None:
    """Record the storage binding a completed refresh keeps in its manifest."""
    from shared.artifact_target_binding import capture_target_build_binding
    from shared.db.models import DataTarget, NamedQueryArtifact, ProjectConnection

    artifact = await session.get(NamedQueryArtifact, artifact_id)
    target = await session.get(DataTarget, artifact.target_id)
    connection = await session.get(ProjectConnection, target.project_connection_id)
    binding = await capture_target_build_binding(target, connection, tenant_session=session)
    artifact.row_manifest = {
        **(artifact.row_manifest or {}),
        "physical_table_name": artifact.physical_table_name,
        "target_binding": binding.to_dict(),
    }


async def _count(session, table: str, model_id: uuid.UUID) -> int:
    col = "id" if table == "models" else "model_id"
    return (
        await session.execute(
            text(f"SELECT count(*) FROM {table} WHERE {col} = :mid"),
            {"mid": model_id},
        )
    ).scalar_one()


async def _make_failed_cleanup_tasks_due(session) -> None:
    """Move every failed cleanup task's retry time into the past (Bug-10534)."""
    from sqlalchemy import update as sa_update

    from shared.db.models import PhysicalCleanupTask

    await session.execute(
        sa_update(PhysicalCleanupTask)
        .where(PhysicalCleanupTask.status == "failed")
        .values(next_attempt_at=text("now() - interval '1 second'"))
    )
    await session.commit()


async def _sqlstate(exc: BaseException) -> str | None:
    orig = getattr(exc, "orig", None)
    return getattr(orig, "sqlstate", None)


# ---------------------------------------------------------------------------
# 1. Serialisation — the cascade must not run through a concurrent lock holder
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_cascade_delete_waits_for_a_concurrent_model_lock_holder(tenant_schema_pool):
    """A definition writer (Save / revert / migration 0194) holds the per-model
    advisory lock. ``delete_model_cascade`` on the SAME model must BLOCK until
    that transaction ends, and then delete everything with no orphan left.

    Before the fix the cascade took no lock at all and ran straight to
    completion — deleting the holder's model out from under it. That is the
    ``assert not done`` below, and it is the whole finding.
    """
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as seed:
            project_id, connection_id = await _seed_project(seed)
            model_id, _join_id = await _seed_model_with_children(
                seed, project_id, connection_id
            )
            await seed.commit()

        holder = factory()
        deleter = factory()
        try:
            # The holder opens a transaction and takes the lock, exactly as
            # revert_to_version / Save / 0194._lock_models do.
            await acquire_model_definition_lock(holder, model_id)

            waiter_pid = (await deleter.execute(text("SELECT pg_backend_pid()"))).scalar_one()
            task = asyncio.create_task(delete_model_cascade(deleter, model_id))
            await wait_for_advisory_waiter(holder, task, waiter_pid)
            assert not task.done(), (
                "delete_model_cascade completed while another transaction held "
                "this model's definition lock — it acquires no lock, so a model "
                "DELETE / project DELETE / import-replace can run straight "
                "through a concurrent Save, revert or tenant migration."
            )

            # Release the lock; the cascade must then complete cleanly.
            await holder.rollback()
            errors = await asyncio.wait_for(task, timeout=30)
            assert errors == [], errors
            await deleter.commit()
        finally:
            await holder.close()
            await deleter.close()

        # Observable end state: the model and every child row are gone. No
        # orphan, no partially-deleted model.
        async with factory() as check:
            for table in ("joins", "measures", "model_tables", "models"):
                assert await _count(check, table, model_id) == 0, (
                    f"{table} still holds rows for the deleted model — the "
                    "cascade left an orphan"
                )


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_model_delete_serializes_a_concurrent_miss_log_upsert():
    """Bug-13386: a miss pins the model row before upserting an existing miss.

    Without the model row lock at the start of the cascade, delete locks the
    miss row, then deleting its served version tries to SET NULL the model's
    version pointer. The writer holds FOR SHARE on that model and waits for the
    deleted miss row: PostgreSQL detects the cycle and aborts one transaction.
    """
    from shared.artifact_build_binding import current_binding
    from shared.db.models import Model, ModelVersion, QueryMissLog

    # This case needs the migration-owned FK absent from ORM create_all. A
    # disposable schema keeps the reusable fixture's catalogue unchanged.
    async with _isolated_schema() as (factory, _schema):
        async with factory() as seed:
            project_id, connection_id = await _seed_project(seed)
            model_id, _ = await _seed_model_with_children(seed, project_id, connection_id)
            version = ModelVersion(
                id=uuid.uuid4(), model_id=model_id, version_number=1,
                snapshot_json={}, created_by="test@example.test",
            )
            seed.add(version)
            await seed.flush()
            model = await seed.get(Model, model_id)
            model.deployed_version_id = version.id
            model.deploy_epoch = 1
            seed.add(QueryMissLog(
                id=uuid.uuid4(), model_id=model_id,
                query_fingerprint="concurrent-miss", miss_reason="no_aggregate",
                served_version_id=version.id, served_deploy_epoch=1,
            ))
            await seed.commit()
            # ORM create_all omits this migration-owned pointer FK. Production
            # has it (0021), so install it in the isolated test schema too.
            await seed.execute(text(
                "ALTER TABLE models ADD CONSTRAINT fk_test_deployed_version "
                "FOREIGN KEY (deployed_version_id) REFERENCES model_versions(id) "
                "ON DELETE SET NULL"
            ))
            await seed.commit()

        writer, deleter, observer = factory(), factory(), factory()
        delete_task = None
        try:
            binding = await current_binding(writer, model_id, share_lock=True)
            assert binding.version_id == version.id
            deleter_pid = (await deleter.execute(text("SELECT pg_backend_pid()"))).scalar_one()
            delete_task = asyncio.create_task(delete_model_cascade(deleter, model_id))

            # Wait for the real database to report the delete's blocked SQL.
            # Before the fix it is DELETE model_versions; after the fix it is
            # the first SELECT models FOR NO KEY UPDATE. No timing guess is involved.
            while True:
                blocked = (await observer.execute(text(
                    "SELECT wait_event_type, query FROM pg_stat_activity WHERE pid = :pid"
                ), {"pid": deleter_pid})).one()
                if blocked.wait_event_type == "Lock":
                    assert "models" in blocked.query or "model_versions" in blocked.query
                    break
                assert not delete_task.done(), delete_task.result() if delete_task.done() else None

            # The query-router writer has already pinned the served model. Its
            # actual ON CONFLICT shape must finish before delete can proceed.
            await writer.execute(text(
                "INSERT INTO query_miss_logs "
                "(id, model_id, query_fingerprint, miss_reason, occurrence_count, "
                "served_version_id, served_deploy_epoch) "
                "VALUES (:id, :mid, 'concurrent-miss', 'no_aggregate', 1, :vid, 1) "
                "ON CONFLICT ON CONSTRAINT uq_query_miss_logs_model_fingerprint_persona "
                "DO UPDATE SET occurrence_count = query_miss_logs.occurrence_count + 1"
            ), {"id": uuid.uuid4(), "mid": model_id, "vid": version.id})
            await writer.commit()

            errors = await delete_task
            assert errors == [], errors
            await deleter.commit()
        finally:
            if delete_task is not None and not delete_task.done():
                delete_task.cancel()
                await asyncio.gather(delete_task, return_exceptions=True)
            await writer.close()
            await deleter.close()
            await observer.close()

        async with factory() as check:
            assert await check.get(Model, model_id) is None
            assert (await check.execute(
                select(QueryMissLog.id).where(QueryMissLog.model_id == model_id)
            )).first() is None


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
@pytest.mark.parametrize("lock_mode", ["update", "no_key_update"])
async def test_model_delete_lock_allows_retirement_event_after_aggregate_claim(lock_mode):
    """The old FOR UPDATE cycle is real; NO KEY UPDATE lets the FK check finish."""
    from shared.db.models import AggregateLifecycleEvent, Model

    async with _isolated_schema() as (factory, _schema):
        async with factory() as seed:
            project_id, connection_id = await _seed_project(seed)
            model_id, _ = await _seed_model_with_children(seed, project_id, connection_id)
            _, aggregate_id = await _seed_aggregate(seed, model_id, connection_id)
            await seed.commit()

        retirement, deleter, observer = factory(), factory(), factory()
        delete_task = None
        try:
            # The sweep claims an aggregate before flushing its event.
            await retirement.execute(text(
                "UPDATE aggregate_definitions SET status = 'retired' WHERE id = :id"
            ), {"id": aggregate_id})

            if lock_mode == "update":
                # Counterfactual: the round-1 lock, at the same position after
                # the advisory lock. The cascade's own weaker lock is reentrant.
                await acquire_model_definition_lock(deleter, model_id)
                await deleter.execute(
                    select(Model.id).where(Model.id == model_id).with_for_update()
                )

            deleter_pid = (await deleter.execute(text("SELECT pg_backend_pid()"))).scalar_one()
            delete_task = asyncio.create_task(delete_model_cascade(deleter, model_id))
            while True:
                await observer.execute(text("SELECT pg_stat_clear_snapshot()"))
                blocked = (await observer.execute(text(
                    "SELECT wait_event_type, query FROM pg_stat_activity WHERE pid = :pid"
                ), {"pid": deleter_pid})).one()
                if blocked.wait_event_type == "Lock" and "aggregate_definitions" in blocked.query:
                    break
                assert not delete_task.done(), delete_task.result() if delete_task.done() else None

            retirement.add(AggregateLifecycleEvent(
                model_id=model_id, aggregate_id=aggregate_id,
                event_type="retired_idle", payload={},
            ))
            retirement_error = None
            try:
                await retirement.flush()
            except DBAPIError as exc:
                retirement_error = exc
                await retirement.rollback()
            else:
                await retirement.commit()

            delete_error = None
            try:
                errors = await delete_task
                assert errors == [], errors
            except DBAPIError as exc:
                delete_error = exc
                await deleter.rollback()
            else:
                await deleter.commit()

            if lock_mode == "update":
                victims = [e for e in (retirement_error, delete_error) if e is not None]
                assert len(victims) == 1
                assert getattr(victims[0].orig, "sqlstate", None) == _DEADLOCK
            else:
                assert retirement_error is None
                assert delete_error is None
                async with factory() as check:
                    assert await check.get(Model, model_id) is None
        finally:
            await retirement.rollback()
            if delete_task is not None:
                await asyncio.gather(delete_task, return_exceptions=True)
            await deleter.rollback()
            await observer.rollback()
            await retirement.close()
            await deleter.close()
            await observer.close()


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_model_delete_route_rolls_back_a_conflict_after_staged_cascade(
    tenant_schema_pool, monkeypatch,
):
    """A 40P01 refusal preserves the real model and its children."""
    from fastapi import HTTPException
    from shared.db.models import Join, Model
    from src.api import models as models_api
    from src.auth.middleware import CurrentUser

    async with _isolated_schema(pool=tenant_schema_pool) as (factory, tenant):
        async with factory() as seed:
            project_id, connection_id = await _seed_project(seed)
            model_id, join_id = await _seed_model_with_children(seed, project_id, connection_id)
            await seed.commit()

        async with factory() as deleting:
            async def tenant_db(_tenant_id):
                yield deleting

            async def abort_after_cascade(db, mid):
                assert await delete_model_cascade(db, mid) == []
                driver_error = Exception("transaction aborted")
                driver_error.sqlstate = _DEADLOCK
                raise DBAPIError("DELETE FROM models", {}, driver_error)

            monkeypatch.setattr(models_api, "get_tenant_db", tenant_db)
            monkeypatch.setattr(models_api, "delete_model_cascade", abort_after_cascade)
            with pytest.raises(HTTPException) as caught:
                await models_api.delete_model(
                    project_id, model_id,
                    CurrentUser(user_id="test@example.test", tenant_id=tenant,
                                email="test@example.test"),
                )
            assert caught.value.status_code == 409
            assert caught.value.detail == "Model deletion conflicted with another operation. Please retry."

        async with factory() as check:
            assert await check.get(Model, model_id) is not None
            assert await check.get(Join, join_id) is not None


# ---------------------------------------------------------------------------
# 2. Lock ORDER — no ABBA deadlock against a lock-holding definition writer
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_cascade_delete_does_not_deadlock_against_a_lock_holding_writer(tenant_schema_pool):
    """The exact ABBA cycle ``0194._lock_models`` warns about, constructed.

    Holder  : advisory lock(M) -> INSERT INTO joins (takes FK ``KEY SHARE`` on
              ``models``[M]) -> UPDATE the pre-existing join row J.
    Cascade : (pre-fix) DELETE FROM joins WHERE model_id = M  (row lock on J)
              -> ... -> DELETE FROM models WHERE id = M (needs to remove
              ``models``[M], blocked by the holder's ``KEY SHARE``).

    Pre-fix that is a cycle: the holder waits on the cascade's row lock on J
    while the cascade waits on the holder's ``KEY SHARE`` on ``models``[M].
    PostgreSQL aborts one side with ``40P01`` MID-CASCADE. Post-fix the cascade
    blocks on the advisory lock as its FIRST statement, never touches ``joins``
    while the holder is live, and the two serialise.
    """
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as seed:
            project_id, connection_id = await _seed_project(seed)
            model_id, join_id = await _seed_model_with_children(
                seed, project_id, connection_id
            )
            await seed.commit()

        holder = factory()
        deleter = factory()
        holder_error: list[BaseException] = []
        try:
            await acquire_model_definition_lock(holder, model_id)
            # Take the FK KEY SHARE on models[M] that the cascade's final
            # DELETE FROM models must wait behind.
            edge = (
                await holder.execute(
                    text(
                        "SELECT t.id AS table_id, c.id AS column_id "
                        "FROM model_tables t JOIN model_columns c "
                        "  ON c.model_table_id = t.id "
                        "WHERE t.model_id = :mid ORDER BY t.table_type"
                    ),
                    {"mid": model_id},
                )
            ).all()
            await holder.execute(
                text(
                    "INSERT INTO joins (id, model_id, left_table_id, "
                    "right_table_id, left_column_id, right_column_id, join_type) "
                    "VALUES (:id, :mid, :lt, :rt, :lc, :rc, 'left')"
                ),
                {
                    "id": uuid.uuid4(), "mid": model_id,
                    "lt": edge[0].table_id, "rt": edge[1].table_id,
                    "lc": edge[0].column_id, "rc": edge[1].column_id,
                },
            )

            cascade = asyncio.create_task(delete_model_cascade(deleter, model_id))

            async def _holder_updates_the_join():
                # Give the cascade time to reach (pre-fix) its joins DELETE, or
                # (post-fix) to park on the advisory lock. Either way this UPDATE
                # then contends with whatever the cascade is holding.
                await asyncio.sleep(1.0)
                try:
                    await holder.execute(
                        text(
                            "UPDATE joins SET join_type = 'full' WHERE id = :jid"
                        ),
                        {"jid": join_id},
                    )
                except BaseException as exc:  # noqa: BLE001 — recorded, re-raised below
                    holder_error.append(exc)

            update = asyncio.create_task(_holder_updates_the_join())
            await asyncio.wait_for(update, timeout=30)

            # PostgreSQL breaks a deadlock by aborting ONE of the two sides, and
            # which one is not ours to choose. Check both before anything else,
            # so a 40P01 is reported as the deadlock it is rather than as a
            # confusing downstream assertion.
            deadlocked: list[str] = []
            if holder_error:
                if await _sqlstate(holder_error[0]) == _DEADLOCK:
                    deadlocked.append("the concurrent definition writer")
                else:
                    raise holder_error[0]
            if cascade.done() and cascade.exception() is not None:
                if await _sqlstate(cascade.exception()) == _DEADLOCK:
                    deadlocked.append("the cascade, mid-delete")
                else:
                    raise cascade.exception()
            if cascade.done() and cascade.exception() is None:
                # ``delete_model_cascade`` catches each step's exception and
                # returns it as a string, so a deadlock that aborts the CASCADE
                # side arrives as a failed step, not as a raised error — and it
                # poisons the transaction, so the whole delete fails.
                failed = [e for e in cascade.result() if "deadlock" in e.lower()]
                if failed:
                    deadlocked.append(f"the cascade, mid-delete ({failed[0][:120]})")
            assert not deadlocked, (
                f"deadlock (40P01) aborted {' and '.join(deadlocked)}. The "
                "cascade reaches joins/models rows without first taking the "
                "model's advisory lock, inverting the lock-then-write order "
                "migration 0194._lock_models sets and documents."
            )

            assert not cascade.done(), (
                "the cascade completed while the holder still owned the model "
                "lock — it took no lock"
            )
            await holder.commit()

            try:
                errors = await asyncio.wait_for(cascade, timeout=30)
            except DBAPIError as exc:
                assert await _sqlstate(exc) != _DEADLOCK, (
                    "the cascade was aborted mid-delete with a deadlock (40P01) "
                    "against a lock-holding definition writer — this is exactly "
                    "the ABBA cycle 0194._lock_models documents."
                )
                raise
            assert errors == [], errors
            await deleter.commit()
        finally:
            await holder.close()
            await deleter.close()

        async with factory() as check:
            for table in ("joins", "measures", "model_tables", "models"):
                assert await _count(check, table, model_id) == 0, (
                    f"{table} still holds rows for the deleted model"
                )


# ---------------------------------------------------------------------------
# 3. The RUNTIME write guard agrees — no unlocked write to a guarded table
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_cascade_delete_passes_the_strict_runtime_write_lock_guard(tenant_schema_pool):
    """``shared/db/model_write_lock_guard.py`` in ``strict`` mode raises on any
    write to a snapshot-owned table without a recorded model lock on that
    connection. The cascade writes ``joins``, ``measures``, ``dimensions`` and
    more, so before the fix every model delete tripped it — and in the default
    ``warn`` mode it has been logging that violation in production all along.
    """
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as seed:
            project_id, connection_id = await _seed_project(seed)
            model_id, _join_id = await _seed_model_with_children(
                seed, project_id, connection_id
            )
            await seed.commit()

        async with factory() as session:
            with guard_mode("strict"):
                errors = await delete_model_cascade(session, model_id)
            assert errors == [], errors
            await session.commit()

        async with factory() as check:
            assert await _count(check, "models", model_id) == 0


# ---------------------------------------------------------------------------
# 4. Project cascade — every model locked, in the order 0194 uses
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_project_cascade_waits_for_a_lock_held_on_any_of_its_models(tenant_schema_pool):
    """A project DELETE fans out over the same primitive. Holding the lock on ONE
    of the project's models must block the whole project cascade — the
    ``{project_id}``-shaped route the static lock-coverage guard cannot see.
    """
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as seed:
            project_id, connection_id = await _seed_project(seed)
            m1, _ = await _seed_model_with_children(seed, project_id, connection_id)
            m2, _ = await _seed_model_with_children(seed, project_id, connection_id)
            await seed.commit()

        # Hold the lock on whichever model the cascade reaches LAST, so the test
        # cannot pass by accident on the first model it happens to visit.
        held = sorted((m1, m2), key=str)[-1]
        holder = factory()
        deleter = factory()
        task = None
        try:
            await acquire_model_definition_lock(holder, held)
            waiter_pid = (await deleter.execute(text("SELECT pg_backend_pid()"))).scalar_one()
            with guard_mode("strict"):
                task = asyncio.create_task(delete_project_cascade(deleter, project_id))
                # Bug-12089: the common lock now holds project KEY SHARE first.
                # Project deletion must wait at its earlier FOR UPDATE, before
                # reaching any model. Prove real blocking by this holder.
                async with asyncio.timeout(5):
                    while True:
                        assert not task.done(), "project cascade bypassed the lock holder"
                        if await holder.scalar(text(
                            "SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))"
                        ), {"pid": waiter_pid}):
                            break
                        await asyncio.sleep(.01)
                assert not task.done(), (
                    "delete_project_cascade completed while one of its models' "
                    "definition locks was held by another transaction"
                )
                await holder.rollback()
                errors = await asyncio.wait_for(task, timeout=30)
                assert errors == [], errors
                await deleter.commit()
        finally:
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            await holder.close()
            await deleter.close()

        async with factory() as check:
            remaining = (
                await check.execute(
                    text("SELECT count(*) FROM models WHERE project_id = :pid"),
                    {"pid": project_id},
                )
            ).scalar_one()
            assert remaining == 0
            assert await _count(check, "joins", m1) == 0


# ---------------------------------------------------------------------------
# Bug-9162 — real PostgreSQL FK proof for the Named Query family
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_bug9162_model_delete_removes_nq_family_and_persists_cleanup_identity(tenant_schema_pool):
    """A real model delete must clear every NQ FK before its target row."""
    from shared.db.models import PhysicalCleanupTask

    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as seed:
            project_id, connection_id = await _seed_project(seed)
            (
                model_id,
                _target_id,
                artifact_id,
                named_query_id,
                run_id,
            ) = await _seed_model_with_named_query(
                seed, project_id, connection_id, "model"
            )
            await _record_named_query_build_location(seed, artifact_id)
            await seed.commit()

        async with factory() as deleter:
            errors = await delete_model_cascade(
                deleter, model_id, cleanup_reason="bug9162_model_delete"
            )
            assert errors == [], errors
            await deleter.commit()

        async with factory() as check:
            assert await _count(check, "models", model_id) == 0
            assert await _count(check, "data_targets", model_id) == 0
            metadata_counts = {
                "named_queries": (
                    "SELECT count(*) FROM named_queries WHERE id = :nqid",
                    {"nqid": named_query_id},
                ),
                "named_query_refresh_policies": (
                    "SELECT count(*) FROM named_query_refresh_policies "
                    "WHERE named_query_id = :nqid",
                    {"nqid": named_query_id},
                ),
                "named_query_refresh_runs": (
                    "SELECT count(*) FROM named_query_refresh_runs "
                    "WHERE named_query_id = :nqid OR id = :rid",
                    {"nqid": named_query_id, "rid": run_id},
                ),
            }
            for table, (statement, params) in metadata_counts.items():
                result = await check.execute(text(statement), params)
                assert result.scalar_one() == 0, table
            artifact_count = await check.execute(
                text(
                    "SELECT count(*) FROM named_query_artifacts "
                    "WHERE id = :aid"
                ),
                {"aid": artifact_id},
            )
            assert artifact_count.scalar_one() == 0
            task = (
                await check.execute(
                    select(PhysicalCleanupTask).where(
                        PhysicalCleanupTask.artifact_id == artifact_id
                    )
                )
            ).scalar_one()
            assert task.artifact_kind == "named_query"
            assert task.model_id == model_id
            assert task.project_id == project_id
            assert task.connection_id == connection_id
            assert task.target_schema == "analytics"
            assert task.qualified_table_name == "analytics.nq_model_result"
            assert task.status == "pending"
            assert task.artifact_id == artifact_id


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_bug9162_project_delete_removes_nq_families_and_keeps_outbox_rows(tenant_schema_pool):
    """The project-shaped cascade must apply the same real FK ordering."""
    from shared.db.models import PhysicalCleanupTask

    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as seed:
            project_id, connection_id = await _seed_project(seed)
            model_ids = []
            artifact_ids = []
            named_query_ids = []
            run_ids = []
            for suffix in ("one", "two"):
                model_id, _target_id, artifact_id, named_query_id, run_id = await _seed_model_with_named_query(
                    seed, project_id, connection_id, suffix
                )
                await _record_named_query_build_location(seed, artifact_id)
                model_ids.append(model_id)
                artifact_ids.append(artifact_id)
                named_query_ids.append(named_query_id)
                run_ids.append(run_id)
            await seed.commit()

        async with factory() as deleter:
            errors = await delete_project_cascade(deleter, project_id)
            assert errors == [], errors
            await deleter.commit()

        async with factory() as check:
            model_count = await check.execute(
                text("SELECT count(*) FROM models WHERE project_id = :pid"),
                {"pid": project_id},
            )
            assert model_count.scalar_one() == 0
            for artifact_id in artifact_ids:
                artifact_count = await check.execute(
                    text(
                        "SELECT count(*) FROM named_query_artifacts "
                        "WHERE id = :aid"
                    ),
                    {"aid": artifact_id},
                )
                assert artifact_count.scalar_one() == 0
            for named_query_id, run_id in zip(named_query_ids, run_ids):
                nq_count = await check.execute(
                    text("SELECT count(*) FROM named_queries WHERE id = :nqid"),
                    {"nqid": named_query_id},
                )
                assert nq_count.scalar_one() == 0
                child_counts = await check.execute(
                    text(
                        "SELECT "
                        "(SELECT count(*) FROM named_query_refresh_policies "
                        "WHERE named_query_id = :nqid) + "
                        "(SELECT count(*) FROM named_query_refresh_runs "
                        "WHERE named_query_id = :nqid OR id = :rid)"
                    ),
                    {"nqid": named_query_id, "rid": run_id},
                )
                assert child_counts.scalar_one() == 0
            tasks = list(
                (
                    await check.execute(
                        select(PhysicalCleanupTask).where(
                            PhysicalCleanupTask.project_id == project_id
                        )
                    )
                ).scalars().all()
            )
            assert {task.artifact_id for task in tasks} == set(artifact_ids)
            assert {task.artifact_kind for task in tasks} == {"named_query"}
            assert {task.requested_by for task in tasks} == {"project_delete"}
            assert all(task.qualified_table_name.startswith("analytics.nq_") for task in tasks)
            assert set(task.model_id for task in tasks) == set(model_ids)


# ---------------------------------------------------------------------------
# 5. CR-1 — an artifact finalisation and a model delete must SERIALISE
# ---------------------------------------------------------------------------


#: How long the finaliser holds its control-plane locks before writing the
#: aggregate row. It only has to outlast the cascade's ~40 single-row DELETE
#: statements (single-digit milliseconds), and must stay far below
#: ``MODEL_DEFINITION_LOCK_TIMEOUT_SECONDS`` (30) so the post-fix wait is a wait
#: and not a timeout.
_FINALISER_HOLD_SECONDS = 2.0


async def _seed_aggregate(
    session,
    model_id: uuid.UUID,
    connection_id: uuid.UUID,
    *,
    already_purged: bool = True,
    count: int = 1,
) -> tuple[uuid.UUID, uuid.UUID]:
    """A ``DataTarget`` and ``count`` ``AggregateDefinition`` rows on it.

    ``already_purged=True`` (the default, used by the lock-order tests) stamps
    ``physical_table_purged_at`` so the cascade's F-020-04 physical drop is a
    no-op — those tests are about metadata lock order, and no target database
    exists here to drop from.

    ``already_purged=False`` leaves the stamp NULL and records the build-time
    target identity so the drop path ACTUALLY runs. TMP-20260811210534687
    lives entirely inside that path, and every pre-existing test in this file
    switched it off, which is precisely how the defect escaped.

    Returns ``(target_id, last_aggregate_id)``.
    """
    from datetime import datetime, timezone

    from shared.artifact_target_binding import apply_target_build_binding, capture_target_build_binding
    from shared.db.models import AggregateDefinition, DataTarget, ProjectConnection

    target_id, aggregate_id = uuid.uuid4(), uuid.uuid4()
    target = DataTarget(
        id=target_id,
        model_id=model_id,
        project_connection_id=connection_id,
        target_type="postgresql",
        display_name="T",
        config={},
    )
    session.add(target)
    await session.flush()
    binding = None
    if not already_purged:
        # These rows represent built storage: preserve the target endpoint
        # captured at build time, as production finalisers do before physical
        # writes. An unbound legacy row cannot safely authorize a DROP.
        connection = await session.get(ProjectConnection, connection_id)
        binding = await capture_target_build_binding(target, connection, tenant_session=session)
    for i in range(count):
        aggregate_id = uuid.uuid4()
        aggregate = AggregateDefinition(
            id=aggregate_id,
            model_id=model_id,
            target_id=target_id,
            physical_table_name=f"agg_t{i}",
            target_schema="aggs",
            status="fresh",
            grain=[],
            physical_table_purged_at=(
                datetime.now(timezone.utc) if already_purged else None
            ),
        )
        if binding is not None:
            apply_target_build_binding(aggregate, binding, built_schema="aggs")
        session.add(aggregate)
    await session.flush()
    return target_id, aggregate_id


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_artifact_finalisation_and_model_delete_do_not_deadlock(tenant_schema_pool):
    """CR-1, reproduced against real PostgreSQL.

    The four artifact finalisers (optimizer aggregate creation incl. predictive
    builds, scheduler full refresh, scheduler incremental refresh, pocket
    finalisation) all funnel through
    ``shared/artifact_target_binding.lock_finalization_rows``. It locks
    ``project_connections`` -> ``data_targets`` -> ``data_sources`` and the
    caller then dirties the artifact row.

    ``delete_model_cascade`` walks the OPPOSITE order: ``aggregate_definitions``
    (cascade_delete.py step list) and only later ``data_sources`` /
    ``data_targets``.

    Before the fix the finalisation took NO advisory lock, so nothing serialised
    the two and the interleaving below is a textbook ABBA:

        finaliser : FOR UPDATE data_targets + data_sources ....... UPDATE agg row
        cascade   :        advisory lock -> DELETE agg row -> DELETE data_sources

    the cascade waits on the finaliser's ``data_sources`` lock while the
    finaliser waits on the cascade's ``aggregate_definitions`` row — 40P01, and
    if the cascade is the side PostgreSQL aborts, its metadata rolls back while
    the source-side DROP TABLE it already issued does not: the model stays
    visible with active definitions pointing at physical tables that are gone.

    After the fix ``lock_finalization_rows`` takes the SAME per-model advisory
    lock as its first statement, so the cascade parks on that lock before it
    touches a single row and the two run one after the other.
    """
    from shared.artifact_target_binding import lock_finalization_rows

    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as seed:
            project_id, connection_id = await _seed_project(seed)
            model_id, _join_id = await _seed_model_with_children(
                seed, project_id, connection_id
            )
            target_id, aggregate_id = await _seed_aggregate(
                seed, model_id, connection_id
            )
            await seed.commit()

        finaliser = factory()
        deleter = factory()
        prelocked = asyncio.Event()
        finaliser_error: list[BaseException] = []

        async def _finalise():
            try:
                await lock_finalization_rows(
                    finaliser,
                    connection_ids=(connection_id,),
                    target_id=target_id,
                    model_id=model_id,
                )
                prelocked.set()
                # Hold the control-plane rows while the cascade runs, then take
                # the artifact row — the write every finaliser makes next.
                await asyncio.sleep(_FINALISER_HOLD_SECONDS)
                await finaliser.execute(
                    text(
                        "UPDATE aggregate_definitions SET is_stale = true "
                        "WHERE id = :aid"
                    ),
                    {"aid": aggregate_id},
                )
                await finaliser.commit()
            except BaseException as exc:  # noqa: BLE001 — inspected below
                finaliser_error.append(exc)
                prelocked.set()

        try:
            finalise = asyncio.create_task(_finalise())
            await asyncio.wait_for(prelocked.wait(), timeout=30)
            cascade = asyncio.create_task(delete_model_cascade(deleter, model_id))

            await asyncio.wait_for(finalise, timeout=60)
            cascade_errors = await asyncio.wait_for(cascade, timeout=60)

            deadlocked: list[str] = []
            if finaliser_error:
                if await _sqlstate(finaliser_error[0]) == _DEADLOCK:
                    deadlocked.append("the artifact finalisation")
                else:
                    raise finaliser_error[0]
            failed = [e for e in cascade_errors if "deadlock" in e.lower()]
            if failed:
                deadlocked.append(f"the model delete, mid-cascade ({failed[0][:120]})")
            assert not deadlocked, (
                f"deadlock (40P01) aborted {' and '.join(deadlocked)}. The "
                "artifact finalisation takes data_targets/data_sources without "
                "first acquiring the model's advisory lock, so it runs the "
                "opposite row order to delete_model_cascade (CR-1). An aborted "
                "delete rolls its metadata back while the physical tables it "
                "already dropped stay dropped."
            )
            assert cascade_errors == [], cascade_errors
            await deleter.commit()
        finally:
            await finaliser.close()
            await deleter.close()

        # Observable end state: the delete completed in full. No model left
        # visible, and no aggregate definition left pointing at storage the
        # cascade already reclaimed.
        async with factory() as check:
            for table in (
                "aggregate_definitions", "data_sources", "data_targets", "models",
            ):
                assert await _count(check, table, model_id) == 0, (
                    f"{table} still holds rows for the deleted model — the "
                    "cascade was aborted part-way through"
                )


# ---------------------------------------------------------------------------
# 6. Bug-8140 + TMP-20260811210534687 — the cascade must issue no pre-commit
#    target DDL and leave no pending ORM state beyond its detached cleanup rows
# ---------------------------------------------------------------------------


def _stub_source_ddl(monkeypatch) -> tuple[list[str], dict]:
    """Neutralise ONLY the target-database DDL and record what it was asked to run.

    The boundary under test is the ORM session/transaction, and that stays a
    real PostgreSQL transaction throughout. The one thing the isolated schema
    cannot provide is a reachable target database for ``DROP TABLE``.

    Bug-8140 moved the owner-delete physical drops out of the metadata
    transaction: ``delete_model_cascade`` / ``delete_project_cascade`` persist
    detached ``PhysicalCleanupTask`` rows, and the caller drains them only
    AFTER its commit through ``shared.physical_cleanup.execute_source_ddl`` —
    which is therefore the symbol this stub replaces (a stub on the legacy
    ``aggregate_table_ops`` symbol would make the guard vacuous twice over).

    The returned ``executed`` list is the ordering witness. It must stay empty
    from the cascade through the metadata commit, and only gain entries once
    the post-commit drain runs — a pre-commit DROP fails the first assertion
    and a drain that silently never ran fails the second. The ``failures``
    switch makes the stub raise for the next N calls so the tests can prove a
    failed post-commit attempt preserves durable retry identity.
    """
    executed: list[str] = []
    failures = {"remaining": 0}

    async def _fake_execute_source_ddl(
        conn_obj, sql, *, tenant_session=None, purpose=None
    ):
        if failures["remaining"] > 0:
            failures["remaining"] -= 1
            raise RuntimeError("target unavailable")
        executed.append(sql)

    monkeypatch.setattr(
        "shared.physical_cleanup.execute_source_ddl", _fake_execute_source_ddl
    )
    return executed, failures


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
@pytest.mark.parametrize("delete_kind", ["model", "project"])
async def test_built_legacy_aggregate_delete_commits_without_drop(
    tenant_schema_pool, monkeypatch, delete_kind,
):
    """Bug-13312: a missing build binding leaves only the old table behind."""
    from shared.db.models import AggregateDefinition, Model, PhysicalCleanupTask, Project
    from shared.physical_cleanup import (
        attempt_scheduled_physical_cleanup, manual_cleanup_aggregates,
    )

    executed_ddl, _ = _stub_source_ddl(monkeypatch)
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, tenant):
        async with factory() as seed:
            project_id, connection_id = await _seed_project(seed)
            model_id, _ = await _seed_model_with_children(seed, project_id, connection_id)
            _, aggregate_id = await _seed_aggregate(
                seed, model_id, connection_id, already_purged=False,
            )
            aggregate = await seed.get(AggregateDefinition, aggregate_id)
            aggregate.built_for_storage_binding = None
            await seed.commit()

        async with factory() as deleting:
            errors = (
                await delete_model_cascade(deleting, model_id)
                if delete_kind == "model"
                else await delete_project_cascade(deleting, project_id)
            )
            assert errors == []
            assert manual_cleanup_aggregates(deleting) == [{
                "tenant": tenant, "model_id": str(model_id),
                "aggregate_id": str(aggregate_id),
                "target_schema": "aggs", "physical_table_name": "agg_t0",
            }]
            assert executed_ddl == []
            await deleting.commit()
            assert await attempt_scheduled_physical_cleanup(deleting) == 0
            assert executed_ddl == []

        async with factory() as check:
            assert await check.get(Model, model_id) is None
            assert await check.get(AggregateDefinition, aggregate_id) is None
            assert (await check.execute(select(PhysicalCleanupTask))).scalars().all() == []
            assert (await check.get(Project, project_id) is None) is (delete_kind == "project")


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
@pytest.mark.parametrize("delete_kind", ["model", "project"])
@pytest.mark.parametrize("repointed", [False, True])
async def test_legacy_delete_audit_commits_with_cleanup_when_audit_level_off(
    tenant_schema_pool, monkeypatch, delete_kind, repointed,
):
    """Bug-13312: unproven tables and their audit identity commit with deletion."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from shared.db.models import AggregateDefinition, AuditEvent, Model, Project, ProjectConnection, TenantSetting
    from shared.security.credential_crypto import decrypt_json, encrypt_json
    from src.api import models as model_api, projects as project_api

    executed_ddl, _ = _stub_source_ddl(monkeypatch)
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, tenant):
        async with factory() as seed:
            project_id, connection_id = await _seed_project(seed)
            model_id, _ = await _seed_model_with_children(seed, project_id, connection_id)
            _, aggregate_id = await _seed_aggregate(
                seed, model_id, connection_id, already_purged=False,
            )
            aggregate = await seed.get(AggregateDefinition, aggregate_id)
            recorded_identity = None
            if repointed:
                recorded_identity = {
                    key: aggregate.built_for_storage_binding[key] for key in (
                        "target_id", "project_connection_id", "routing_fingerprint",
                    )
                }
                connection = await seed.get(ProjectConnection, connection_id)
                credentials = decrypt_json(connection.encrypted_credentials)
                connection.encrypted_credentials = encrypt_json({
                    **credentials, "host": "repointed.example.test",
                })
            else:
                aggregate.built_for_storage_binding = None
            await seed.merge(TenantSetting(key="audit.log_level", value_json="off"))
            await seed.commit()

        async def tenant_db(_tenant):
            async with factory() as db:
                yield db

        user = SimpleNamespace(tenant_id=tenant, email="owner@example.test")
        if delete_kind == "model":
            monkeypatch.setattr(model_api, "get_tenant_db", tenant_db)
            monkeypatch.setattr(model_api, "emit_webhook", AsyncMock())
            await model_api.delete_model(project_id, model_id, current_user=user)
        else:
            monkeypatch.setattr(project_api, "get_tenant_db", tenant_db)
            await project_api.delete_project(project_id, current_user=user, _=None)

        async with factory() as check:
            assert await check.get(Model, model_id) is None
            assert (await check.get(Project, project_id) is None) is (delete_kind == "project")
            event = (await check.execute(select(AuditEvent).where(
                AuditEvent.action == f"{delete_kind}.delete",
                AuditEvent.target_id == (model_id if delete_kind == "model" else project_id),
            ))).scalar_one()
            expected = {
                "tenant": tenant, "model_id": str(model_id),
                "aggregate_id": str(aggregate_id),
                "target_schema": "aggs", "physical_table_name": "agg_t0",
            }
            if repointed:
                record = event.detail["manual_cleanup_aggregates"][0]
                assert record["recorded_connection_identity"] == recorded_identity
                assert record["current_connection_identity"]["target_id"] == recorded_identity["target_id"]
                assert record["current_connection_identity"]["project_connection_id"] == recorded_identity["project_connection_id"]
                assert record["current_connection_identity"]["routing_fingerprint"] != recorded_identity["routing_fingerprint"]
                expected.update({
                    "recorded_connection_identity": recorded_identity,
                    "current_connection_identity": record["current_connection_identity"],
                })
            assert event.detail == {"manual_cleanup_aggregates": [expected]}
            assert executed_ddl == []


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_failed_metadata_delete_rolls_back_cleanup_without_target_ddl(tenant_schema_pool, monkeypatch):
    """Bug-8969: an aborted metadata transaction cannot drop a live artifact."""
    from shared.db.models import AggregateDefinition, Model, PhysicalCleanupTask
    from shared.physical_cleanup import attempt_scheduled_physical_cleanup

    executed_ddl, _failures = _stub_source_ddl(monkeypatch)
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as seed:
            project_id, connection_id = await _seed_project(seed)
            model_id, _ = await _seed_model_with_children(seed, project_id, connection_id)
            _target, aggregate_id = await _seed_aggregate(seed, model_id, connection_id, already_purged=False)
            await seed.commit()
        async with factory() as session:
            with guard_mode("strict"):
                assert await delete_model_cascade(session, model_id) == []
                await session.flush()
                assert (await session.execute(select(PhysicalCleanupTask))).scalar_one().artifact_id == aggregate_id
                assert executed_ddl == []
                with pytest.raises(DBAPIError):
                    await session.execute(text("SELECT 1/0"))
                await session.rollback()
            assert await attempt_scheduled_physical_cleanup(session) == 0
            assert executed_ddl == []
        async with factory() as check:
            assert await check.get(Model, model_id) is not None
            assert await check.get(AggregateDefinition, aggregate_id) is not None
            assert (await check.execute(select(PhysicalCleanupTask))).scalars().all() == []


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_model_delete_with_live_aggregate_tables_leaves_no_pending_orm_state(
    tenant_schema_pool,
    monkeypatch,
):
    """TMP-20260811210534687 + Bug-8140: deleting a model that HAS aggregates.

    History (TMP-20260811210534687): the old cascade ran the F-020-04 physical
    drops inside the metadata transaction, and ``drop_aggregate_physical_table``
    left two ORM mutations pending per drop — the ``physical_table_purged_at``
    stamp and a ``purged`` ``AggregateLifecycleEvent`` carrying the
    ``model_id`` of the model being deleted. Every cascade step is a Core
    ``text()`` execute and SQLAlchemy 2.0 autoflushes only on ORM-enabled
    statements, so the pending rows outlived the whole cascade — including
    ``DELETE FROM models`` — and were inserted by the first ORM statement the
    caller ran afterwards (``audit()``'s ``select(TenantSetting)``), violating
    ``aggregate_lifecycle_events_model_id_fkey`` and 500'ing the route. The
    metadata rolled back while the already-committed ``DROP TABLE``s did not.

    Bug-8140 changed the contract this test now pins. The cascade performs NO
    target DDL inside its transaction: it persists complete detached
    ``PhysicalCleanupTask`` rows that commit atomically with the metadata
    delete, and the endpoint drains them only after commit. This test replays
    the endpoint's exact sequence — cascade, one ORM statement, commit,
    post-commit drain — and asserts all four halves of the contract:

      * the cascade leaves no pending ORM state other than the detached
        cleanup rows (no FK-violating ``AggregateLifecycleEvent``, nothing
        dirty) and the commit succeeds;
      * no DDL runs before or during commit — the drop is strictly
        post-commit, so a rollback can never be half-applied on the target;
      * a failing post-commit drain preserves complete durable retry
        identity (status/attempts/identity survive the owner rows' deletion);
      * the retry drain drops the right physical tables and records terminal
        success evidence.
    """
    from shared.db.models import PhysicalCleanupTask, TenantSetting
    from shared.physical_cleanup import (
        attempt_scheduled_physical_cleanup,
        drain_physical_cleanup_tasks,
    )

    from sqlalchemy import select

    executed_ddl, failures = _stub_source_ddl(monkeypatch)

    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as seed:
            project_id, connection_id = await _seed_project(seed)
            model_id, _join_id = await _seed_model_with_children(
                seed, project_id, connection_id
            )
            await _seed_aggregate(
                seed, model_id, connection_id, already_purged=False, count=2
            )
            await seed.commit()

        async with factory() as session:
            errors = await delete_model_cascade(session, model_id)
            assert errors == [], errors

            # Ordering, first half: the cascade's transaction issues NO target
            # DDL. A pre-commit DROP is irreversible on rollback and would
            # orphan the metadata delete — the exact Bug-8140 failure mode.
            assert executed_ddl == [], (
                "delete_model_cascade issued target DDL inside the metadata "
                f"transaction — drops must run only after commit: {executed_ddl}"
            )

            # Snapshot the session's pending ORM state BEFORE the flush, so the
            # assertion below can name what leaked even though the flush itself
            # is what failed pre-fix.
            leaked_new = [type(o).__name__ for o in session.new]
            leaked_dirty = [type(o).__name__ for o in session.dirty]

            # The ONLY pending state the cascade may leave is detached
            # cleanup rows, which flush atomically with the metadata delete.
            # (ORM-enabled reads inside identity resolution may legitimately
            # flush earlier tasks mid-cascade, so the durable count — not the
            # pending count — is asserted after commit below.)
            assert "AggregateLifecycleEvent" not in leaked_new, (
                "the cascade left a purged AggregateLifecycleEvent pending. It "
                "carries the model_id of the model just deleted, so the next "
                "flush violates aggregate_lifecycle_events_model_id_fkey."
            )
            assert set(leaked_new) <= {"PhysicalCleanupTask"}, (
                "delete_model_cascade returned pending ORM state other than "
                f"detached cleanup rows (new={leaked_new}, "
                f"dirty={leaked_dirty})."
            )
            assert not leaked_dirty, (
                "delete_model_cascade dirtied rows it then deleted "
                f"(dirty={leaked_dirty})."
            )

            # Exactly what ``delete_model`` / ``delete_project`` do next: one
            # ORM-enabled statement (this is audit()'s own first query) — which
            # DOES autoflush — and then commit.
            await session.execute(
                select(TenantSetting.value_json).where(
                    TenantSetting.key == "audit.log_level"
                )
            )
            await session.commit()

            # Ordering, second half: commit persisted the metadata delete and
            # the cleanup rows atomically, and STILL no DDL ran. The drop is a
            # strictly post-commit consumer invoked by the caller, not by the
            # commit itself.
            assert executed_ddl == [], (
                "target DDL ran before the post-commit drain: " f"{executed_ddl}"
            )

            # Both detached cleanup rows are durable now — the commit flushed
            # and persisted them atomically with the metadata delete.
            tasks = list(
                (
                    await session.execute(
                        select(PhysicalCleanupTask).order_by(
                            PhysicalCleanupTask.qualified_table_name
                        )
                    )
                ).scalars().all()
            )
            assert len(tasks) == 2, [t.id for t in tasks]
            for task in tasks:
                assert task.status == "pending"
                assert task.connection_id and task.project_id and task.model_id
                assert task.connection_type == "postgresql"
            assert {t.qualified_table_name for t in tasks} == {
                "aggs.agg_t0",
                "aggs.agg_t1",
            }, [t.qualified_table_name for t in tasks]

            # Post-commit drain, first attempt: both target drops fail. The
            # durable rows — not this request — own retry, so a failure must
            # preserve complete detached identity and count the attempt.
            failures["remaining"] = 2
            attempted = await attempt_scheduled_physical_cleanup(session)
            assert attempted == 2, attempted
            assert executed_ddl == [], (
                "a failed drop must not be recorded as executed: "
                f"{executed_ddl}"
            )

            tasks = list(
                (
                    await session.execute(
                        select(PhysicalCleanupTask).order_by(
                            PhysicalCleanupTask.qualified_table_name
                        )
                    )
                ).scalars().all()
            )
            assert len(tasks) == 2
            for task in tasks:
                assert task.status == "failed", task.id
                assert task.attempts == 1
                assert task.next_attempt_at is not None
                assert task.completed_at is None
                assert (
                    task.error_message
                    and "target unavailable" in task.error_message
                )
                # Complete detached identity survives the owner rows' deletion.
                assert task.connection_id and task.project_id and task.model_id
                assert task.connection_type == "postgresql"
            assert {t.qualified_table_name for t in tasks} == {
                "aggs.agg_t0",
                "aggs.agg_t1",
            }, [t.qualified_table_name for t in tasks]

            # Retry drain (the scheduler's shape: no explicit ids, claimable
            # due rows) drops the right physical tables and records terminal
            # evidence.
            # Bug-10534: a failed attempt is retried after a back-off, not
            # immediately. Advance past it the way the scheduler's clock would.
            await _make_failed_cleanup_tasks_due(session)
            await drain_physical_cleanup_tasks(session)
            assert sorted(executed_ddl) == [
                'DROP TABLE IF EXISTS "aggs"."agg_t0"',
                'DROP TABLE IF EXISTS "aggs"."agg_t1"',
            ], executed_ddl

            tasks = list(
                (await session.execute(select(PhysicalCleanupTask)))
                .scalars()
                .all()
            )
            assert len(tasks) == 2
            for task in tasks:
                assert task.status == "succeeded"
                assert task.attempts == 2
                assert task.completed_at is not None
                assert task.next_attempt_at is None
                assert task.error_message is None

        async with factory() as check:
            for table in (
                "aggregate_lifecycle_events",
                "aggregate_definitions",
                "data_targets",
                "models",
            ):
                assert await _count(check, table, model_id) == 0, (
                    f"{table} still holds rows for the deleted model"
                )


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_project_delete_with_live_aggregate_tables_survives_bug_9006(
    tenant_schema_pool,
    monkeypatch,
):
    """TMP-20260811210534687 + Bug-8140 on the OTHER caller of the same primitive.

    ``delete_project_cascade`` calls ``delete_model_cascade`` per model, and the
    per-model loop is itself the caller whose next ORM statement flushes the
    previous model's pending state — ``_collect_model_physical_tables``'
    ``select(AggregateDefinition)`` for model 2 autoflushes model 1's pending
    rows after model 1's ``models`` row is gone. That select is wrapped in a
    log-and-continue ``except``, so pre-fix the FK-violating purge event was
    swallowed into a warning and the poisoned session then failed every
    remaining step.

    Under the Bug-8140 contract the only pending rows the loop flushes are the
    detached ``PhysicalCleanupTask`` inserts (which carry no FKs at all), and
    no DDL runs anywhere in the project transaction. This test pins that on
    real Postgres: the per-model flush is safe, the commit succeeds, the drops
    stay strictly post-commit, and the drain's failure/retry lifecycle
    preserves identity for every one of the project's tasks.

    CLAUDE.md's shared-primitive rule: the fix is in the cascade, so both
    callers are covered — and this asserts it rather than assuming it.
    """
    from shared.db.models import PhysicalCleanupTask, TenantSetting
    from shared.physical_cleanup import (
        attempt_scheduled_physical_cleanup,
        drain_physical_cleanup_tasks,
    )

    from sqlalchemy import select

    executed_ddl, failures = _stub_source_ddl(monkeypatch)

    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as seed:
            project_id, connection_id = await _seed_project(seed)
            m1, _ = await _seed_model_with_children(seed, project_id, connection_id)
            m2, _ = await _seed_model_with_children(seed, project_id, connection_id)
            for mid in (m1, m2):
                await _seed_aggregate(
                    seed, mid, connection_id, already_purged=False, count=2
                )
            await seed.commit()

        async with factory() as session:
            errors = await delete_project_cascade(session, project_id)
            assert errors == [], errors

            # Bug-8140 ordering: nothing in the project transaction may issue
            # target DDL — model 1's drops included.
            assert executed_ddl == [], (
                "delete_project_cascade issued target DDL inside the metadata "
                f"transaction — drops must run only after commit: {executed_ddl}"
            )
            leaked_new = [type(o).__name__ for o in session.new]
            leaked_dirty = [type(o).__name__ for o in session.dirty]
            assert set(leaked_new) <= {"PhysicalCleanupTask"}, (
                "delete_project_cascade left pending ORM state other than "
                f"detached cleanup rows (new={leaked_new}, "
                f"dirty={leaked_dirty})."
            )
            assert not leaked_dirty, f"new={leaked_new}, dirty={leaked_dirty}"
            await session.execute(
                select(TenantSetting.value_json).where(
                    TenantSetting.key == "audit.log_level"
                )
            )
            await session.commit()
            assert executed_ddl == [], (
                "target DDL ran before the post-commit drain: " f"{executed_ddl}"
            )

            # All four detached cleanup rows are durable now.
            tasks = list(
                (await session.execute(select(PhysicalCleanupTask)))
                .scalars()
                .all()
            )
            assert len(tasks) == 4, [t.id for t in tasks]
            for task in tasks:
                assert task.status == "pending"
                assert task.model_id in (m1, m2)
                assert task.connection_id and task.project_id
                assert task.qualified_table_name in {
                    "aggs.agg_t0",
                    "aggs.agg_t1",
                }

            # Post-commit drain, first attempt: every drop fails; each of the
            # four durable tasks must keep its retry identity.
            failures["remaining"] = 4
            attempted = await attempt_scheduled_physical_cleanup(session)
            assert attempted == 4, attempted
            assert executed_ddl == [], executed_ddl
            tasks = list(
                (await session.execute(select(PhysicalCleanupTask)))
                .scalars()
                .all()
            )
            assert len(tasks) == 4
            for task in tasks:
                assert task.status == "failed", task.id
                assert task.attempts == 1
                assert task.model_id in (m1, m2)
                assert task.connection_id and task.project_id
                assert task.qualified_table_name in {
                    "aggs.agg_t0",
                    "aggs.agg_t1",
                }

            # Retry drain succeeds for all four and records terminal evidence.
            # Bug-10534: a failed attempt is retried after a back-off, not
            # immediately. Advance past it the way the scheduler's clock would.
            await _make_failed_cleanup_tasks_due(session)
            await drain_physical_cleanup_tasks(session)
            assert len(executed_ddl) == 4, executed_ddl
            assert {sql.split(" ")[-1] for sql in executed_ddl} == {
                '"aggs"."agg_t0"',
                '"aggs"."agg_t1"',
            }, executed_ddl
            tasks = list(
                (await session.execute(select(PhysicalCleanupTask)))
                .scalars()
                .all()
            )
            for task in tasks:
                assert task.status == "succeeded"
                assert task.attempts == 2

        async with factory() as check:
            for mid in (m1, m2):
                for table in ("aggregate_lifecycle_events", "models"):
                    assert await _count(check, table, mid) == 0, (
                        f"{table} still holds rows for deleted model {mid}"
                    )
            assert (
                await check.execute(
                    text("SELECT count(*) FROM projects WHERE id = :pid"),
                    {"pid": project_id},
                )
            ).scalar_one() == 0


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_publication_checks_reuse_without_rewriting_the_build(tenant_schema_pool, monkeypatch):
    from copy import deepcopy

    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from shared.artifact_version_gate import artifact_built_for_current, serving_pair
    from shared.tests.real_pg import registered_tenant_authority
    from shared.db.models import (
        AggregateDefinition, Dimension, Join, Measure, Model, ModelColumn, ModelParameter, ModelVersion,
        NamedQuery, NamedQueryArtifact, PocketDefinition,
    )
    from shared.db.model_write_lock_guard import model_write_lock_exempt
    from shared.model_snapshot.serialiser import snapshot_model
    from src.api import versions

    async with (
        registered_tenant_authority(_DB_URL, monkeypatch) as tenant_id,
        _isolated_schema(pool=tenant_schema_pool) as (factory, _schema),
    ):
        async with factory() as db:
            db.info["tenant_id"] = tenant_id
            project_id, connection_id = await _seed_project(db)
            async with model_write_lock_exempt(db, "test: seed unpublished model before acquiring its lock"):
                model_id, join_id = await _seed_model_with_children(db, project_id, connection_id)
            await acquire_model_definition_lock(db, model_id)
            model = await db.get(Model, model_id)
            model.slug = "orders"
            join = await db.get(Join, join_id)
            sales = await db.scalar(select(Measure).where(Measure.model_id == model_id))
            sales.name, sales.source_column_id = "sales", join.left_column_id
            unused = ModelColumn(id=uuid.uuid4(), model_table_id=join.left_table_id,
                                 column_name="returned", data_type="integer")
            unused_id = unused.id
            db.add(unused)
            await db.flush()
            db.add_all([
                ModelParameter(model_id=model_id, name="@reporting_period", param_type="number",
                               default_value=1, description="Reporting period"),
                ModelParameter(model_id=model_id, name="@unused", param_type="number", default_value=2),
                Dimension(model_id=model_id, name="region", source_column_id=join.right_column_id),
                Measure(model_id=model_id, name="returns", source_column_id=unused.id),
                Measure(model_id=model_id, name="double_sales", measure_type="calculated",
                        expression='measure("sales") * 2'),
            ])
            target_id, agg_id = await _seed_aggregate(db, model_id, connection_id, already_purged=False)
            agg = await db.get(AggregateDefinition, agg_id)
            agg.is_stale = False
            pocket = PocketDefinition(
                id=uuid.uuid4(), model_id=model_id, target_id=target_id, status="fresh",
                physical_table_name="held_pocket", defining_sql="SELECT * FROM orders WHERE sales > @reporting_period",
                query_fingerprint="query", predicate_set_hash="predicates",
            )
            query = NamedQuery(id=uuid.uuid4(), model_id=model_id, name="Orders", definition_sql="SELECT * FROM orders")
            explicit = NamedQuery(id=uuid.uuid4(), model_id=model_id, name="Sales only",
                                  definition_sql="SELECT double_sales FROM orders")
            ordered = NamedQuery(id=uuid.uuid4(), model_id=model_id, name="Regional sales",
                                 definition_sql="SELECT region, SUM(sales) AS total_sales FROM orders "
                                                "GROUP BY region ORDER BY total_sales DESC")
            filtered = NamedQuery(id=uuid.uuid4(), model_id=model_id, name="Filtered sales",
                                  definition_sql="SELECT SUM(sales) AS returns FROM orders "
                                                 "WHERE returns > 0 ORDER BY returns")
            other_pocket = PocketDefinition(
                model_id=model_id, target_id=target_id, status="fresh", physical_table_name="held_region",
                defining_sql="SELECT * FROM orders WHERE region = 1",
                query_fingerprint="region", predicate_set_hash="region",
            )
            db.add_all([query, pocket, other_pocket, explicit, ordered, filtered])
            await db.flush()
            named = NamedQueryArtifact(
                id=uuid.uuid4(), named_query_id=query.id, target_id=target_id,
                physical_table_name="held_orders", target_schema="analytics", status="fresh",
            )
            projected = NamedQueryArtifact(
                id=uuid.uuid4(), named_query_id=explicit.id, target_id=target_id,
                physical_table_name="held_sales", target_schema="analytics", status="fresh",
            )
            regional, restricted = [
                NamedQueryArtifact(named_query_id=q.id, target_id=target_id, physical_table_name=table,
                                   target_schema="analytics", status="fresh")
                for q, table in ((ordered, "held_regional"), (filtered, "held_filtered"))
            ]
            db.add_all([named, projected, regional, restricted])
            old = uuid.uuid4()
            artifacts = [agg, pocket, named, projected, regional, restricted, other_pocket]
            for row in artifacts:
                row.built_for_version_id, row.built_for_epoch = old, 1
                row.built_from_source_connection_id = connection_id
                row.build_select_sql = "SELECT 1 AS amount"
            regional.build_select_sql = (
                "SELECT region, SUM(k) AS total_sales FROM (VALUES (1, 2)) AS fact(region, k) "
                "GROUP BY region ORDER BY total_sales DESC"
            )
            restricted.build_select_sql = (
                "SELECT SUM(k) AS returns FROM (VALUES (1, 2)) AS fact(k, returned) WHERE returned > 0 ORDER BY returns"
            )
            regional.row_manifest = {"columns": ["region", "total_sales"], "physical_table_name": "held_regional"}
            pocket.row_manifest = {"columns": ["region", "sales", "returns", "double_sales"]}
            other_pocket.row_manifest = deepcopy(pocket.row_manifest)
            other_pocket.build_select_sql = (
                "SELECT * FROM (VALUES (1, 2, 3, 4)) AS fact(region, sales, returns, double_sales) WHERE region = 1"
            )
            projected.build_select_sql = "SELECT SUM(k) * 2 AS double_sales FROM (VALUES (1), (2)) AS fact(k)"
            named.build_select_sql = "SELECT k AS sales, returned AS returns FROM (VALUES (1, 0)) AS fact(k, returned)"
            unbound = AggregateDefinition(
                id=uuid.uuid4(), model_id=model_id, target_id=target_id, grain=[],
                physical_table_name="missing_input", status="fresh", is_stale=False,
                built_for_version_id=old, built_for_epoch=1,
                built_from_source_connection_id=connection_id,
                build_select_sql="SELECT missing_input FROM (SELECT 1 AS amount) AS orders",
            )
            updating = AggregateDefinition(
                model_id=model_id, target_id=target_id, grain=[], physical_table_name="updating",
                status="fresh", is_stale=False, built_for_version_id=old, built_for_epoch=1,
                built_from_source_connection_id=connection_id, build_select_sql="SELECT 1",
            )
            db.add_all([unbound, updating])
            await db.flush()
            snapshot = await snapshot_model(model_id, db)
            db.add(ModelVersion(id=old, model_id=model_id, version_number=1,
                                snapshot_json=snapshot, created_by="fixture"))
            await db.flush()
            model.deployed_version_id, model.deploy_epoch = old, 1
            await db.commit()

            user = SimpleNamespace(tenant_id=tenant_id, email="author@example.com")

            async def tenant_db(_tenant):
                yield db

            monkeypatch.setattr(versions, "get_tenant_db", tenant_db)
            monkeypatch.setattr(versions, "_ensure_model_access", AsyncMock(return_value=model))
            monkeypatch.setattr(versions, "_evict_query_router_cache", AsyncMock())
            monkeypatch.setattr(versions, "emit_webhook", AsyncMock())
            # No physical model tables for join profiling. The saved build
            # queries themselves bind against real PostgreSQL below.
            monkeypatch.setattr(versions, "source_probe", AsyncMock(return_value=SimpleNamespace(threshold=0)))
            monkeypatch.setattr(versions, "_validate_join_population_on_deploy", AsyncMock(return_value=[]))
            monkeypatch.setattr(versions, "_validate_fact_group_paths_on_deploy", AsyncMock(return_value=([], [])))

            async def offline():
                await versions.undeploy_model(project_id, model_id, user)
                assert model.deployed_version_id is None
                for row in artifacts:
                    assert not artifact_built_for_current(*serving_pair(row), model.deployed_version_id, model.deploy_epoch)

            async def publish(definition):
                await acquire_model_definition_lock(db, model_id)
                epoch = model.deploy_epoch + 1
                if definition is snapshot:
                    version = await db.get(ModelVersion, old)
                else:
                    version = ModelVersion(model_id=model_id, version_number=epoch,
                                           snapshot_json=definition, created_by="fixture")
                    db.add(version)
                    await db.flush()
                await versions.stage_model_publication(
                    db, model, version, project_id=project_id, model_id=model_id,
                    model_display_name=model.display_name, current_user=user, system_db=None,
                    checks=versions.ModelPublicationChecks(None),
                )
                await db.commit()
                for row in artifacts:
                    await db.refresh(row)
                assert (model.deployed_version_id, model.deploy_epoch) == (version.id, epoch)
                return version.id, epoch

            def assert_reused(current):
                for row in artifacts:
                    assert (row.built_for_version_id, row.built_for_epoch) == (old, 1)
                    assert serving_pair(row) == current
                    assert row.status == "fresh"
                assert not agg.is_stale
                assert pocket.physical_table_name == "held_pocket"
                assert pocket.row_manifest == {"columns": ["region", "sales", "returns", "double_sales"]}
                assert regional.physical_table_name == "held_regional"
                assert regional.row_manifest == {"columns": ["region", "total_sales"], "physical_table_name": "held_regional"}
                assert not any(row.publication_rebuild for row in artifacts[1:])

            await offline()
            await acquire_model_definition_lock(db, model_id)
            updating.source_update_epoch = 1
            await db.commit()
            assert await publish(snapshot) == (old, 3)
            assert_reused((old, 3))
            await db.refresh(unbound)
            await db.refresh(updating)
            assert unbound.is_stale and unbound.reuse_version_id is None
            assert updating.is_stale and updating.reuse_version_id is None

            await offline()
            await acquire_model_definition_lock(db, model_id)
            # Same version, but no proof that these builds served at epoch 3.
            unproven = [
                AggregateDefinition(
                    model_id=model_id, target_id=target_id, grain=[], physical_table_name=table,
                    status="fresh", is_stale=False, built_for_version_id=old, built_for_epoch=epoch,
                    built_from_source_connection_id=connection_id, build_select_sql="SELECT 1",
                )
                for table, epoch in (("superseded", 1), ("missing_epoch", None))
            ]
            db.add_all(unproven)
            await db.commit()
            assert await publish(snapshot) == (old, 5)
            assert_reused((old, 5))
            for row in unproven:
                await db.refresh(row)
                assert row.is_stale and row.reuse_version_id is None

            cosmetic = snapshot
            for field, value in (("description", "Management reporting period"), ("display_name", "Period")):
                cosmetic = deepcopy(cosmetic)
                next(p for p in cosmetic["model_parameters"] if p["name"] == "@reporting_period")[field] = value
                assert_reused(await publish(cosmetic))

            cosmetic = deepcopy(cosmetic)
            cosmetic["measures"][0]["description"] = "New caption"
            cosmetic["model"]["canvas_layout"] = {"zoom": 2}
            cosmetic["model_parameters"].reverse()
            next(p for p in cosmetic["model_parameters"] if p["name"] == "@unused")["default_value"] = 3
            assert_reused(await publish(cosmetic))

            await offline()
            cosmetic = deepcopy(cosmetic)
            next(p for p in cosmetic["model_parameters"] if p["name"] == "@reporting_period")["default_value"] = 2
            current = await publish(cosmetic)
            assert pocket.status == "stale" and pocket.publication_rebuild
            assert other_pocket.physical_table_name == "held_region"
            assert other_pocket.row_manifest == {"columns": ["region", "sales", "returns", "double_sales"]}
            assert (other_pocket.built_for_version_id, other_pocket.built_for_epoch) == (old, 1)
            assert not other_pocket.publication_rebuild
            for row in (agg, named, projected, other_pocket):
                assert row.status == "fresh" and serving_pair(row) == current

            expanded = deepcopy(cosmetic)
            added = next(m for m in expanded["measures"] if m["name"] == "sales")
            expanded["measures"].append(dict(added, id=str(uuid.uuid4()), name="added"))
            current = await publish(expanded)
            assert other_pocket.status == "stale" and other_pocket.publication_rebuild
            assert named.status == "stale" and named.publication_rebuild
            assert serving_pair(projected) == current

            scoped = deepcopy(expanded)
            next(m for m in scoped["measures"] if m["name"] == "returns")["default_agg"] = "max"
            next(c for c in scoped["columns"] if c["id"] == str(unused_id))["data_type"] = "bigint"
            current = await publish(scoped)
            assert restricted.status == "stale" and restricted.publication_rebuild
            assert regional.status == "fresh" and serving_pair(regional) == current
            assert projected.status == "fresh" and not projected.publication_rebuild
            assert serving_pair(projected) == serving_pair(agg) == current
            assert (projected.built_for_version_id, projected.built_for_epoch) == (old, 1)
            assert projected.physical_table_name == "held_sales"

            different = deepcopy(scoped)
            next(m for m in different["measures"] if m["name"] == "sales")["default_agg"] = "min"
            await publish(different)
            assert regional.status == "stale" and regional.publication_rebuild
            assert projected.status == "stale" and projected.publication_rebuild
            assert not agg.is_stale
            final = deepcopy(different)
            final["joins"][0]["join_type"] = "inner" if snapshot["joins"][0]["join_type"] != "inner" else "left"
            await publish(final)
            assert agg.is_stale
            assert pocket.status == named.status == "stale"
            assert pocket.publication_rebuild and named.publication_rebuild


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_model_delete_leaves_no_unused_shared_dimension(tenant_schema_pool):
    """Bug-19714: copies that own a shared dimension of one name can all be deleted."""
    from shared.db.models import ConformedDimension, Dimension, FactGroup, FactGroupDimensionBinding, Model

    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as seed:
            project_id, connection_id = await _seed_project(seed)
            unused, used, used_too, user, other_user = [
                (await _seed_model_with_children(seed, project_id, connection_id))[0] for _ in range(5)
            ]
            shared = {
                owner: ConformedDimension(project_id=project_id, owner_model_id=owner, name="region")
                for owner in (unused, used, used_too)
            }
            seed.add_all(shared.values())
            await seed.flush()

            async def bind(model_id, identity):
                dimension = Dimension(model_id=model_id, name=f"region_{uuid.uuid4().hex[:6]}")
                group = FactGroup(model_id=model_id, name="g", slug="g")
                seed.add_all([dimension, group])
                await seed.flush()
                seed.add(FactGroupDimensionBinding(
                    model_id=model_id, fact_group_id=group.id, dimension_id=dimension.id,
                    conformed_dimension_id=identity.id,
                ))

            await bind(unused, shared[unused])
            await bind(user, shared[used])
            await bind(other_user, shared[used_too])
            await seed.commit()
            ids = {owner: identity.id for owner, identity in shared.items()}

        for model_id in (unused, used, used_too):
            async with factory() as session:
                assert await delete_model_cascade(session, model_id) == []
                await session.commit()

        async with factory() as check:
            assert await check.get(Model, used_too) is None
            assert await check.get(ConformedDimension, ids[unused]) is None
            assert (await check.get(ConformedDimension, ids[used])).owner_model_id is None
            assert (await check.get(ConformedDimension, ids[used_too])).owner_model_id == other_user
            bound = (await check.execute(select(FactGroupDimensionBinding.conformed_dimension_id))).scalars().all()
            assert set(bound) == {ids[used], ids[used_too]}
