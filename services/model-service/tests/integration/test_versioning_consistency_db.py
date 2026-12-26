"""Real-async DB guards for the two model-versioning correctness defects.

These prove behaviour a mocked session cannot: snapshot isolation (Bug-7980)
and atomic complete revert of named-set definition + governance (Bug-7982).
Skipped unless ``TESSALLITE_VERSIONING_DB_URL`` (or the importer-harness URL)
points at a reachable Postgres.

Run:
    cd tessallite/services/model-service
    TESSALLITE_VERSIONING_DB_URL=postgresql+asyncpg://user:pw@localhost:5432/db \
      pytest tests/integration/test_versioning_consistency_db.py -v
"""
from __future__ import annotations

import os
import uuid
import importlib.util
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator
import types

import pytest
from sqlalchemy import event, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from shared.db.models import (
    DataSource,
    Dimension,
    KPI,
    KPIUsage,
    KPIVersion,
    Model,
    ModelColumn,
    ModelTable,
    Measure,
    NamedSet,
    NamedSetUsage,
    NamedSetVersion,
    Project,
    ProjectConnection,
    UserDefinedAttribute,
    UserDefinedAttributeColumnRef,
)
from shared.security.credential_crypto import encrypt_json
from shared.model_snapshot.rehydrator import rehydrate_into_live
from src.api._model_lock import (
    acquire_model_definition_lock,
    model_advisory_lock_key,
)
from src.api import user_defined_attributes as uda_api
from shared.schemas.pydantic_models import UserDefinedAttributeUpdate

from .schema_setup import create_tenant_tables

pytestmark = [pytest.mark.integration]

_DB_URL = os.environ.get("TESSALLITE_VERSIONING_DB_URL") or os.environ.get(
    "TESSALLITE_IMPORTER_REHYDRATION_DB_URL"
)


def _mk_engine(schema: str):
    # Pass the isolated namespace at connection startup. An ordinary SET in a
    # connect hook is rolled back when SQLAlchemy returns the connection to
    # its pool, so a later transaction can silently land in public.
    return create_async_engine(
        _DB_URL,
        future=True,
        connect_args={"server_settings": {"search_path": schema}},
    )


@asynccontextmanager
async def _isolated_schema(*, tables=None, pool=None) -> AsyncIterator[tuple[async_sessionmaker, str]]:
    if pool is not None:
        async with pool.schema(_DB_URL, tables=tables) as schema:
            async with _schema_sessions(schema, tables=tables) as factory:
                yield factory, schema
        return
    schema = f"versioning_consistency_{uuid.uuid4().hex}"
    boot = create_async_engine(_DB_URL, future=True)
    async with boot.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        await conn.execute(text(f'SET search_path TO "{schema}"'))
        await create_tenant_tables(conn, tables=tables)
    await boot.dispose()

    try:
        async with _schema_sessions(schema, tables=tables) as factory:
            yield factory, schema
    finally:
        drop = create_async_engine(_DB_URL, future=True)
        try:
            async with drop.begin() as conn:
                await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        finally:
            await drop.dispose()


@asynccontextmanager
async def _schema_sessions(schema, *, tables=None):
    engine = _mk_engine(schema)
    missing_relations = []
    if tables is not None:
        @event.listens_for(engine.sync_engine, "handle_error")
        def _missing_fixture_relation(context):
            # Optional production features may catch DB errors. An omitted
            # fixture table must not silently turn those paths into no-ops.
            if getattr(context.original_exception, "sqlstate", None) == "42P01":
                missing_relations.append(str(context.original_exception))

    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        yield factory
    finally:
        await engine.dispose()
        assert not missing_relations, "Incomplete test schema: " + "; ".join(missing_relations)


async def _seed_model(session: AsyncSession) -> uuid.UUID:
    project_id = uuid.uuid4()
    model_id = uuid.uuid4()
    session.add(
        Project(id=project_id, slug=f"p-{project_id.hex[:8]}", display_name="P")
    )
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
    return model_id


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_dimension_expression_refusal_and_supported_persistence(client, override_auth, monkeypatch):
    """Raw expressions never write; validated UDA/source backings and explicit clears persist."""
    from shared.db.model_lock import acquire_model_definition_lock as real_lock
    from shared.db.model_write_lock_guard import guard_mode
    from shared.db.models import UserAccessBinding
    from shared.model_snapshot.serialiser import snapshot_model
    from src.api import dimensions as dim_api
    from src.auth import rbac

    refusal = {
        "detail": "calc_expression cannot be set directly. Create a validated "
        "user-defined attribute and set user_defined_attribute_id instead."
    }
    monkeypatch.setattr(dim_api, "acquire_model_definition_lock", real_lock)
    monkeypatch.setattr(uda_api, "acquire_model_definition_lock", real_lock)
    async with _isolated_schema() as (factory, schema):
        table_id, column_id, replacement_id, legacy_id = (uuid.uuid4() for _ in range(4))
        async with factory() as seed:
            model_id = await _seed_model(seed)
            project_id = (await seed.get(Model, model_id)).project_id
            await real_lock(seed, model_id)
            connection = ProjectConnection(
                project_id=project_id, display_name="Isolated metadata fixture",
                # Static UDA validation and snapshots need metadata, never source credentials.
                connection_type="postgresql", encrypted_credentials=b"unused-metadata-fixture", config={},
            )
            seed.add(connection)
            await seed.flush()
            source = DataSource(
                model_id=model_id, project_connection_id=connection.id,
                source_type="postgresql", display_name="Isolated metadata fixture", config={},
            )
            seed.add(source)
            await seed.flush()
            seed.add(ModelTable(
                id=table_id, model_id=model_id, source_id=source.id, table_type="fact",
                physical_name=f"{schema}.fact", alias="fact", display_name="Fact",
            ))
            await seed.flush()
            seed.add_all([
                ModelColumn(id=column_id, model_table_id=table_id, column_name="amount", data_type="numeric"),
                ModelColumn(id=replacement_id, model_table_id=table_id, column_name="replacement", data_type="integer"),
            ])
            await seed.flush()
            seed.add_all([
                Dimension(
                    id=legacy_id, model_id=model_id, name="Legacy", source_column_id=column_id,
                    calc_expression="sqrt(amount)", calc_expression_tables=[str(table_id)],
                ),
                UserAccessBinding(
                    user_identity=override_auth.user_id, project_id=project_id, model_id=model_id, role="admin",
                ),
            ])
            await seed.commit()

        async def tenant_db(_tenant):
            async with factory() as db:
                yield db

        for owner in (dim_api, uda_api, rbac):
            monkeypatch.setattr(owner, "get_tenant_db", tenant_db)
        base = f"/api/v1/projects/{project_id}/models/{model_id}"
        writes = []
        engine = factory.kw["bind"].sync_engine

        def capture_write(_conn, _cursor, statement, _parameters, _context, _many):
            if statement.lstrip().split(None, 1)[0].upper() in {"INSERT", "UPDATE", "DELETE"}:
                writes.append(statement)

        event.listen(engine, "before_cursor_execute", capture_write)
        try:
            with guard_mode("strict"):
                create = await client.post(f"{base}/dimensions", json={
                    "name": "Unsupported", "calc_expression": "sqrt(amount)",
                })
                update = await client.patch(f"{base}/dimensions/{legacy_id}", json={
                    "name": "Must not change", "calc_expression": "sqrt(replacement)",
                    "source_table_id": str(table_id), "source_column_name": "must_not_be_created",
                })
            assert [(r.status_code, r.json()) for r in (create, update)] == [(422, refusal), (422, refusal)]
            assert writes == [], "a refused expression mutated persistent definitions"
        finally:
            event.remove(engine, "before_cursor_execute", capture_write)

        async with factory() as check:
            legacy = await check.get(Dimension, legacy_id)
            assert (legacy.name, legacy.source_column_id, legacy.calc_expression, legacy.calc_expression_tables) == (
                "Legacy", column_id, "sqrt(amount)", [str(table_id)],
            )
            assert (await check.execute(select(Dimension.id))).scalars().all() == [legacy_id]
            assert set((await check.execute(select(ModelColumn.column_name))).scalars()) == {"amount", "replacement"}

        with guard_mode("strict"):
            uda = await client.post(f"{base}/tables/{table_id}/user-defined-attributes", json={
                "name": "row_root", "expression": "sqrt(amount)", "output_data_type": "numeric",
            })
            assert uda.status_code == 201, uda.text
            uda_id = uda.json()["id"]
            calculated = await client.post(f"{base}/dimensions", json={
                "name": "RowRoot", "user_defined_attribute_id": uda_id, "calc_expression": None,
            })
            physical = await client.post(f"{base}/dimensions", json={
                "name": "Amount", "source_table_id": str(table_id), "source_column_name": "amount",
                "calc_expression": None,
            })
            assert calculated.status_code == physical.status_code == 201, (calculated.text, physical.text)
            for response in (calculated, physical):
                assert response.json()["data_type"] == "numeric"
                assert response.json()["calc_expression"] is None
                reread = await client.get(f"{base}/dimensions/{response.json()['id']}")
                assert reread.status_code == 200, reread.text
                assert reread.json()["data_type"] == "numeric"
            calculated_id = uuid.UUID(calculated.json()["id"])
            physical_id = uuid.UUID(physical.json()["id"])

            edited = await client.patch(f"{base}/dimensions/{legacy_id}", json={"description": "Updated description"})
            assert edited.status_code == 200, edited.text
            assert edited.json()["calc_expression"] == "sqrt(amount)"
            assert edited.json()["calc_expression_tables"] == [str(table_id)]
            cleared = await client.patch(f"{base}/dimensions/{legacy_id}", json={"calc_expression": None})
            assert cleared.status_code == 200, cleared.text
            assert cleared.json()["calc_expression"] is None
            assert cleared.json()["calc_expression_tables"] is None

            remapped_uda = await client.patch(f"{base}/dimensions/{physical_id}", json={
                "user_defined_attribute_id": uda_id, "calc_expression": None,
            })
            assert remapped_uda.status_code == 200, remapped_uda.text
            assert remapped_uda.json()["source_column_id"] is None
            assert remapped_uda.json()["data_type"] == "numeric"
            remapped_source = await client.patch(f"{base}/dimensions/{physical_id}", json={
                "source_table_id": str(table_id), "source_column_name": "replacement", "calc_expression": None,
            })
            assert remapped_source.status_code == 200, remapped_source.text
            assert remapped_source.json()["user_defined_attribute_id"] is None
            assert remapped_source.json()["data_type"] == "integer"

        async with factory() as check:
            persisted = {dim.id: dim for dim in (await check.execute(select(Dimension))).scalars()}
            assert set(persisted) == {legacy_id, physical_id, calculated_id}
            assert all(dim.calc_expression is None and dim.calc_expression_tables is None for dim in persisted.values())
            assert (persisted[legacy_id].source_column_id, persisted[legacy_id].description) == (
                column_id, "Updated description",
            )
            assert (persisted[physical_id].source_column_id, persisted[physical_id].user_defined_attribute_id) == (
                replacement_id, None,
            )
            assert (persisted[calculated_id].source_column_id, str(persisted[calculated_id].user_defined_attribute_id)) == (
                None, uda_id,
            )
            assert (await check.execute(select(UserDefinedAttributeColumnRef.column_id))).scalars().all() == [column_id]
            await real_lock(check, model_id)
            snapshot = await snapshot_model(model_id, check)
            snap_dimensions = {row["id"]: row for row in snapshot["dimensions"]}
            assert snap_dimensions[str(calculated_id)]["user_defined_attribute_id"] == uda_id
            assert snap_dimensions[str(physical_id)]["source_column_id"] == str(replacement_id)
            assert snap_dimensions[str(legacy_id)]["calc_expression"] is None
            assert snapshot["user_defined_attributes"][0]["output_data_type"] == "numeric"


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_revert_refuses_foreign_versions_without_loading_their_snapshots(
    tenant_schema_pool, client, override_auth, monkeypatch,
):
    """Bug-11803: model ownership constrains the read, before the 404."""
    from shared.db.model_write_lock_guard import guard_mode, model_write_lock_exempt
    from shared.db.models import ModelVersion, UserAccessBinding
    from src.api import versions
    from src.auth import rbac

    async with _isolated_schema(
        pool=tenant_schema_pool, tables=("model_versions", "user_access_bindings"),
    ) as (factory, _schema):
        own_id, foreign_id, unknown_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        async with factory() as seed:
            async with model_write_lock_exempt(seed, "test: model-scoped saved versions"):
                model_id, foreign_model_id = await _seed_model(seed), await _seed_model(seed)
                project_id = (await seed.get(Model, model_id)).project_id
                seed.add_all([
                    ModelVersion(
                        id=ident, model_id=owner, version_number=1,
                        snapshot_json={"model": {"id": str(owner)}}, created_by="fixture",
                    )
                    for ident, owner in ((own_id, model_id), (foreign_id, foreign_model_id))
                ])
                seed.add(UserAccessBinding(
                    user_identity=override_auth.user_id, project_id=project_id,
                    model_id=model_id, role="admin",
                ))
                await seed.commit()

        async def tenant_db(_tenant):
            async with factory() as db:
                yield db

        monkeypatch.setattr(versions, "get_tenant_db", tenant_db)
        monkeypatch.setattr(rbac, "get_tenant_db", tenant_db)
        loaded = []

        def version_loaded(version, _context):
            loaded.append(version.id)

        event.listen(ModelVersion, "load", version_loaded)
        try:
            with guard_mode("strict"):
                responses = [
                    await client.post(
                        f"/api/v1/projects/{project_id}/models/{model_id}/versions/{ident}/revert",
                        json={"confirm": str(ident)},
                    )
                    for ident in (foreign_id, unknown_id)
                ]
        finally:
            event.remove(ModelVersion, "load", version_loaded)
        assert [(r.status_code, r.json()) for r in responses] == [
            (404, {"detail": "Version not found"}), (404, {"detail": "Version not found"}),
        ]
        assert loaded == [], "revert fetched an unauthorised snapshot before refusing it"
        async with factory() as check:
            assert set((await check.execute(select(ModelVersion.id))).scalars()) == {own_id, foreign_id}
            assert await check.scalar(select(Model.deployed_version_id).where(Model.id == model_id)) is None


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
@pytest.mark.parametrize("boundary", ["cls", "aggregate", "pocket", "source", "target", "named_query"])
@pytest.mark.parametrize("operation", ["revert", "discard", "discard_declared", "discard_deployed"])
async def test_deployed_legacy_revert_preserves_live_dependencies(
    client, override_auth, monkeypatch, boundary, operation,
):
    """Bug-12088/11778/11779/11780: a draft restore preserves all serving state.

    The historical version predates a tagged column and a Named Query and used
    different connections. Run the registered route, real RBAC, model lock and
    PostgreSQL transaction; only external Git/webhook/cache I/O is isolated.
    Each parameter witnesses a distinct live dependency that rehydration used
    to change even though the deployed version and epoch stayed fixed.

    Bug-14649: discarding an unsaved edit to the deployed version itself is
    allowed; it restores the draft, keeps every saved version, the deploy
    pointer, the epoch and the materialised tables' serving state, and is
    audited.
    """
    from copy import deepcopy
    from unittest.mock import AsyncMock
    from shared.db.model_write_lock_guard import guard_mode, model_write_lock_exempt
    from shared.db.models import (
        AggregateColumn, AggregateDefinition, AuditEvent, DataTag, DataTarget, FactGroup,
        FactGroupTableBinding, Join, ModelVersion, NamedQuery, NamedQueryArtifact,
        Persona, PersonaTagRestriction, PhysicalCleanupTask, PocketDefinition,
        PocketRefreshRun, TenantSetting, UserAccessBinding, data_tag_columns,
    )
    from shared.model_snapshot.serialiser import snapshot_model
    from src.api import versions
    from src.auth import rbac

    from shared.security.restricted_column_closure import restricted_column_ids

    # This case owns a physical Named Query table as well as the ORM schema.
    async with _isolated_schema() as (factory, schema):
        async with factory() as seed:
            async with model_write_lock_exempt(seed, "test: deployed and historical definitions"):
                model_id = await _seed_model(seed)
                model = await seed.get(Model, model_id)
                project_id = model.project_id
                old_connection_id, connection_id = uuid.uuid4(), uuid.uuid4()
                seed.add_all([
                    ProjectConnection(
                        id=ident, project_id=project_id, display_name=label,
                        connection_type="postgresql", encrypted_credentials=_real_source_credentials(),
                    )
                    for ident, label in ((old_connection_id, "Historical"), (connection_id, "Current"))
                ])
                await seed.flush()
                source_id, target_id = uuid.uuid4(), uuid.uuid4()
                seed.add(DataSource(
                    id=source_id, model_id=model_id, project_connection_id=connection_id,
                    source_type="postgresql", display_name="Source", default_schema=schema,
                ))
                seed.add(DataTarget(
                    id=target_id, model_id=model_id, project_connection_id=connection_id,
                    target_type="postgresql", display_name="Target", config={"schema": schema},
                ))
                await seed.flush()
                model.target_id = target_id
                fact_id, dim_id = uuid.uuid4(), uuid.uuid4()
                seed.add_all([
                    ModelTable(
                        id=ident, model_id=model_id, source_id=source_id,
                        table_type=kind, physical_name=name, alias=name, display_name=name,
                    )
                    for ident, kind, name in ((fact_id, "fact", "sales"), (dim_id, "dim_detail", "customer"))
                ])
                await seed.flush()
                fact_key, dim_key, value_id, sensitive_id = [uuid.uuid4() for _ in range(4)]
                seed.add_all([
                    ModelColumn(id=ident, model_table_id=table, column_name=name, data_type="integer")
                    for ident, table, name in (
                        (fact_key, fact_id, "customer_id"), (dim_key, dim_id, "id"),
                        (value_id, fact_id, "amount"), (sensitive_id, fact_id, "private_amount"),
                    )
                ])
                await seed.flush()
                seed.add(Join(
                    model_id=model_id, left_table_id=fact_id, right_table_id=dim_id,
                    left_column_id=fact_key, right_column_id=dim_key,
                    join_type="left", cardinality="many_to_one",
                ))
                group_id, measure_id = uuid.uuid4(), uuid.uuid4()
                seed.add(FactGroup(id=group_id, model_id=model_id, name="Sales", slug="sales"))
                seed.add(Measure(
                    id=measure_id, model_id=model_id, name="Amount",
                    source_column_id=value_id, default_agg="sum",
                ))
                persona_id, tag_id = uuid.uuid4(), uuid.uuid4()
                seed.add(Persona(id=persona_id, model_id=model_id, name="Analyst", slug="analyst"))
                seed.add(DataTag(id=tag_id, model_id=model_id, tag_name="Private"))
                await seed.flush()
                seed.add(FactGroupTableBinding(fact_group_id=group_id, model_table_id=fact_id))
                seed.add(PersonaTagRestriction(persona_id=persona_id, data_tag_id=tag_id))
                await seed.execute(data_tag_columns.insert().values(tag_id=tag_id, model_column_id=sensitive_id))
                legacy_id, deployed_id = uuid.uuid4(), uuid.uuid4()
                aggregate_id, pocket_id, query_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
                disabled = operation == "discard_deployed" and boundary == "aggregate"
                seed.add(AggregateDefinition(
                    id=aggregate_id, model_id=model_id, target_id=target_id,
                    physical_table_name="held_aggregate", is_stale=False,
                    status="disabled" if disabled else "active",
                    invalid_reason="A referenced measure was disabled" if disabled else None,
                    built_for_version_id=deployed_id, built_for_epoch=7,
                ))
                seed.add(PocketDefinition(
                    id=pocket_id, model_id=model_id, target_id=target_id,
                    physical_table_name="held_pocket", defining_sql="SELECT amount FROM sales",
                    query_fingerprint="query", predicate_set_hash="predicates", status="fresh",
                    built_for_version_id=deployed_id, built_for_epoch=7,
                ))
                seed.add(NamedQuery(id=query_id, model_id=model_id, name="Amounts", definition_sql="SELECT amount FROM sales"))
                await seed.flush()
                seed.add(AggregateColumn(
                    aggregate_definition_id=aggregate_id, measure_id=measure_id,
                    physical_col_name="amount_sum", stat_type="sum",
                ))
                run_id = uuid.uuid4()
                seed.add(PocketRefreshRun(
                    id=run_id, pocket_definition_id=pocket_id, refresh_mode="full", status="succeeded",
                ))
                seed.add(NamedQueryArtifact(
                    named_query_id=query_id, target_id=target_id, physical_table_name="held_named_query",
                    target_schema=schema, status="fresh", built_for_version_id=deployed_id, built_for_epoch=7,
                ))
                await seed.flush()
                pocket = await seed.get(PocketDefinition, pocket_id)
                pocket.active_refresh_run_id = run_id
                await seed.flush()
                deployed_snapshot = await snapshot_model(model_id, seed)
                legacy_snapshot = deepcopy(deployed_snapshot)
                legacy_snapshot["joins"][0].update(join_type="many_to_one", cardinality=None)
                legacy_snapshot["columns"] = [c for c in legacy_snapshot["columns"] if c["id"] != str(sensitive_id)]
                legacy_snapshot["data_tags"] = []
                legacy_snapshot["persona_tag_restrictions"] = []
                legacy_snapshot["named_queries"] = []
                for family in ("data_sources", "data_targets"):
                    legacy_snapshot[family][0]["project_connection_id"] = str(old_connection_id)
                if operation == "discard_declared":
                    legacy_snapshot["joins"] = deepcopy(deployed_snapshot["joins"])
                history_rows = [(legacy_id, 1, legacy_snapshot), (deployed_id, 2, deployed_snapshot)]
                if operation != "revert":
                    # The newest saved draft is not necessarily the deployment.
                    history_rows.append((uuid.uuid4(), 3, legacy_snapshot))
                seed.add_all([
                    ModelVersion(id=ident, model_id=model_id, version_number=number, snapshot_json=snapshot, created_by="fixture")
                    for ident, number, snapshot in history_rows
                ])
                await seed.flush()
                model.deployed_version_id, model.deploy_epoch = deployed_id, 7
                model.predictive_built_for_version_id, model.predictive_built_for_epoch = deployed_id, 7
                seed.add(UserAccessBinding(
                    user_identity=override_auth.user_id, project_id=project_id, model_id=model_id,
                    role="modeler" if operation == "discard_deployed" else "admin",
                ))
                if operation == "discard_deployed":
                    seed.add(TenantSetting(key="audit.log_level", value_json="off"))
                await seed.execute(text("CREATE TABLE held_named_query (amount integer)"))
                await seed.execute(text("INSERT INTO held_named_query VALUES (42)"))
                await seed.commit()

        async def serving_state(db):
            async def artifact(cls, ident):
                return dict((await db.execute(select(cls.__table__).where(cls.id == ident))).mappings().one())
            return {
                "cls": await restricted_column_ids(db, persona_id),
                "aggregate": await artifact(AggregateDefinition, aggregate_id),
                "pocket": await artifact(PocketDefinition, pocket_id),
                "source": await artifact(DataSource, source_id),
                "target": await artifact(DataTarget, target_id),
                "named_query": (
                    (await db.execute(select(NamedQuery.id))).scalars().all(),
                    (await db.execute(select(NamedQueryArtifact.__table__))).mappings().all(),
                    (await db.execute(select(PhysicalCleanupTask.artifact_id))).scalars().all(),
                    (await db.execute(text("SELECT amount FROM held_named_query"))).scalars().all(),
                ),
            }

        async with factory() as before:
            expected = await serving_state(before)
            assert expected["cls"] == {sensitive_id}
            original_model = dict((await before.execute(select(Model.__table__))).mappings().one())
        if operation == "discard_deployed":
            async with factory() as edit:
                async with model_write_lock_exempt(edit, "test: an unsaved draft edit"):
                    (await edit.get(Measure, measure_id)).name = "Edited amount"
                    await edit.commit()

        async def tenant_db(_tenant):
            async with factory() as db:
                yield db

        eviction, webhook, git = AsyncMock(), AsyncMock(), AsyncMock(return_value=None)
        monkeypatch.setattr(versions, "get_tenant_db", tenant_db)
        monkeypatch.setattr(rbac, "get_tenant_db", tenant_db)
        monkeypatch.setattr(versions, "_evict_query_router_cache", eviction)
        monkeypatch.setattr(versions, "emit_webhook", webhook)
        monkeypatch.setattr(versions, "git_target", git)
        writes = []
        engine = factory.kw["bind"].sync_engine

        def capture_write(_conn, _cursor, statement, _parameters, _context, _many):
            verb = statement.lstrip().split(None, 1)[0].upper()
            if verb in {"INSERT", "UPDATE", "DELETE", "DROP", "TRUNCATE"}:
                writes.append(verb)

        event.listen(engine, "before_cursor_execute", capture_write)
        try:
            with guard_mode("strict"):
                response = await client.post(
                    f"/api/v1/projects/{project_id}/models/{model_id}/" + (
                        f"versions/{legacy_id}/revert" if operation == "revert" else "discard-draft"
                    ),
                    json=(
                        {"confirm": str(legacy_id)} if operation == "revert"
                        else {"to": "deployed"} if operation == "discard_deployed" else None
                    ),
                )
        finally:
            event.remove(engine, "before_cursor_execute", capture_write)

        if operation == "discard_deployed":
            assert response.status_code == 200, response.text
            assert response.json()["restored_to_version"] == 2
        else:
            assert response.status_code in {200, 409}, response.text
        async with factory() as check:
            actual = await serving_state(check)
            # Assert the affected persisted outcome before the HTTP refusal, so
            # the old route demonstrates the actual loss at each boundary.
            if operation == "discard_deployed":
                assert actual == expected
            else:
                assert actual[boundary] == expected[boundary]
            model_row = dict((await check.execute(select(Model.__table__))).mappings().one())
            if operation == "discard_deployed":
                # Restoring the model's own definition rewrites its row; only
                # the write time may differ.
                model_row.pop("updated_at")
                original_model.pop("updated_at")
            assert model_row == original_model
            history = (await check.execute(select(ModelVersion).order_by(ModelVersion.version_number))).scalars().all()
            assert [(v.id, v.snapshot_json) for v in history] == [(ident, snap) for ident, _, snap in history_rows]
            draft = await snapshot_model(model_id, check)
            assert {k: v for k, v in draft.items() if k != "exported_at"} == {
                k: v for k, v in deployed_snapshot.items() if k != "exported_at"
            }
            audits = (await check.execute(
                select(AuditEvent.detail).where(AuditEvent.action == "model.discard_draft")
            )).scalars().all()
        eviction.assert_not_awaited()
        webhook.assert_not_awaited()
        git.assert_not_awaited()
        if operation == "discard_deployed":
            assert audits == [{"restored_to_version": 2, "discarded_to": "deployed"}]
            return
        assert response.status_code == 409, response.text
        assert "join types" in response.json()["detail"]
        assert "Undeploy" in response.json()["detail"]
        assert writes == []


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_discard_to_deployed_restores_deleted_kpi_as_unpublished(
    tenant_schema_pool, client, override_auth, monkeypatch,
):
    """Bug-14590, Bug-14649, Bug-18010: only explicit KPI publication admits a restored KPI."""
    from datetime import datetime, timedelta, timezone

    from shared.auth.project_access import load_authorized_model
    from shared.db.model_write_lock_guard import guard_mode
    from shared.db.models import AuditEvent, KPISnapshot, ModelVersion, UserAccessBinding
    from shared.model_snapshot.serialiser import snapshot_model
    from src.api import _scope, kpis, versions
    from src.auth import rbac
    from src.kpi_deploy_resolver import ResolvedKpi, resolve_served_kpi

    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        deleted_id, surviving_id, deployed_id, latest_id = (uuid.uuid4() for _ in range(4))
        historical_publication = datetime.now(timezone.utc) - timedelta(days=1)
        async with factory() as seed:
            model_id = await _seed_model(seed)
            model = await seed.get(Model, model_id)
            project_id = model.project_id
            await acquire_model_definition_lock(seed, model_id)
            seed.add_all([
                KPI(id=ident, model_id=model_id, name=name, expression="1", is_deployed=True,
                    deployed_at=historical_publication)
                for ident, name in ((deleted_id, "Deleted KPI"), (surviving_id, "Surviving KPI"))
            ])
            await seed.flush()
            seed.add(KPISnapshot(kpi_id=surviving_id, value=42))
            deployed_snapshot = await snapshot_model(model_id, seed)
            model.description = "Saved draft"
            await seed.flush()
            latest_snapshot = await snapshot_model(model_id, seed)
            seed.add_all([
                ModelVersion(id=ident, model_id=model_id, version_number=number,
                             snapshot_json=snapshot, created_by="fixture")
                for ident, number, snapshot in (
                    (deployed_id, 1, deployed_snapshot), (latest_id, 2, latest_snapshot),
                )
            ])
            seed.add(UserAccessBinding(
                user_identity=override_auth.user_id, project_id=project_id,
                model_id=model_id, role="modeler",
            ))
            await seed.flush()
            model.deployed_version_id, model.deploy_epoch = deployed_id, 7
            await seed.commit()

        async def tenant_db(_tenant):
            async with factory() as db:
                yield db

        for owner in (kpis, versions, rbac):
            monkeypatch.setattr(owner, "get_tenant_db", tenant_db)
        monkeypatch.setattr(kpis, "ensure_model_in_project", _scope.ensure_model_in_project)
        monkeypatch.setattr(kpis, "load_authorized_model", load_authorized_model)
        base = f"/api/v1/projects/{project_id}/models/{model_id}"
        with guard_mode("strict"):
            deleted = await client.delete(f"{base}/kpis/{deleted_id}")
            assert deleted.status_code == 204, deleted.text
            unpublished = await client.post(f"{base}/kpis/{surviving_id}/undeploy")
            assert unpublished.status_code == 200, unpublished.text
            discard = await client.post(f"{base}/discard-draft", json={"to": "deployed"})
            assert discard.status_code == 200, discard.text

        draft = await client.get(f"{base}/kpis")
        assert draft.status_code == 200, draft.text
        restored = next(row for row in draft.json() if row["id"] == str(deleted_id))
        assert (restored["name"], restored["expression"]) == ("Deleted KPI", "1")
        async with factory() as check:
            model = await check.get(Model, model_id)
            kpi = await check.get(KPI, deleted_id)
            assert (kpi.is_deployed, kpi.deployed_at) == (False, None)
            served = await resolve_served_kpi(check, model, kpi)
            assert isinstance(served, ResolvedKpi)
            assert not kpis._kpi_published_for_consumption(served.kpi, model)
            assert await check.scalar(select(AuditEvent.id).where(AuditEvent.action == "kpi.deploy")) is None
            assert (model.deployed_version_id, model.deploy_epoch) == (deployed_id, 7)
            history = await check.scalars(select(ModelVersion).where(ModelVersion.model_id == model_id))
            assert {row.id: row.snapshot_json for row in history} == {
                deployed_id: deployed_snapshot, latest_id: latest_snapshot,
            }
            surviving = await check.get(KPI, surviving_id)
            assert (surviving.is_deployed, surviving.deployed_at) == (False, None)
            assert await check.scalar(select(KPISnapshot.value).where(KPISnapshot.kpi_id == surviving_id)) == 42
        catalogue = await client.get(f"{base}/kpis", params={"deployed_only": True})
        assert catalogue.status_code == 200, catalogue.text
        assert catalogue.json() == []

        with guard_mode("strict"):
            published = await client.post(f"{base}/kpis/{deleted_id}/deploy")
            assert published.status_code == 200, published.text
        async with factory() as check:
            model = await check.get(Model, model_id)
            kpi = await check.get(KPI, deleted_id)
            assert kpi.deployed_at > historical_publication
            served = await resolve_served_kpi(check, model, kpi)
            assert isinstance(served, ResolvedKpi)
            assert kpis._kpi_published_for_consumption(served.kpi, model)
            event = (await check.scalars(select(AuditEvent).where(AuditEvent.action == "kpi.deploy"))).one()
            assert (event.target_id, event.actor_email) == (deleted_id, override_auth.email)
            assert event.detail == {"model_id": str(model_id)}


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_git_retry_reads_only_the_path_models_version(
    tenant_schema_pool, client, override_auth, monkeypatch,
):
    """Bug-11387: a refused foreign snapshot must never be loaded by the ORM."""
    from unittest.mock import AsyncMock, Mock
    import yaml
    from shared.db.models import ModelVersion, UserAccessBinding
    from shared.db.model_write_lock_guard import guard_mode, model_write_lock_exempt
    from shared.git import model_repo
    from src.api import versions
    from src.auth import rbac

    async with _isolated_schema(
        pool=tenant_schema_pool,
        tables=("model_versions", "user_access_bindings"),
    ) as (factory, _schema):
        own_id, foreign_id, unknown_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        async with factory() as seed:
            model_id = await _seed_model(seed)
            foreign_model_id = await _seed_model(seed)
            model = await seed.get(Model, model_id)
            project_id = model.project_id
            own_snapshot = {
                "model": {"slug": model.slug, "canvas_layout": {"x": 1}},
                "personas": [{"slug": "sales", "default_filters": {"@code": " 001 "}}],
                "model_parameters": [{"name": "@code", "param_type": "string"}],
            }
            foreign_snapshot = {"model": {"slug": "foreign-private-model"}}
            async with model_write_lock_exempt(seed, "test: initial saved versions"):
                seed.add_all([
                    ModelVersion(
                        id=version_id, model_id=owner, version_number=1,
                        snapshot_json=snapshot, created_by=override_auth.email,
                        git_save_status="failure", git_save_error="remote_unavailable",
                    )
                    for version_id, owner, snapshot in (
                        (own_id, model_id, own_snapshot),
                        (foreign_id, foreign_model_id, foreign_snapshot),
                    )
                ])
                seed.add(UserAccessBinding(
                    user_identity=override_auth.user_id,
                    project_id=project_id, model_id=model_id, role="modeler",
                ))
                await seed.commit()

        async def tenant_db(_tenant):
            async with factory() as db:
                yield db

        async def git_target(_db, requested_project_id):
            assert requested_project_id == project_id
            # The attempt is committed and its lock released before Git I/O.
            async with factory() as check:
                saved = await check.get(ModelVersion, own_id)
                assert saved.git_save_attempts == 1
                assert saved.git_save_status == "unknown"
                assert await check.scalar(
                    text("SELECT pg_try_advisory_xact_lock(:key)"),
                    {"key": model_advisory_lock_key(model_id)},
                ) is True
            return model_repo.GitRemote(url="https://example.invalid/repo.git"), "project"

        target = AsyncMock(side_effect=git_target)
        push = Mock(return_value="commit-sha")
        monkeypatch.setattr(versions, "get_tenant_db", tenant_db)
        monkeypatch.setattr(rbac, "get_tenant_db", tenant_db)
        monkeypatch.setattr(versions, "git_target", target)
        monkeypatch.setattr(model_repo, "ensure_model_version", push)
        loaded_versions = []

        def version_loaded(version, _context):
            # Keep the load history, not the ORM's weak identity map: an old
            # unscoped get can load and then discard the refused object.
            loaded_versions.append(version.id)

        event.listen(ModelVersion, "load", version_loaded)
        try:
            prefix = f"/api/v1/projects/{project_id}/models/{model_id}/versions"
            with guard_mode("strict"):
                refusals = [
                    await client.post(f"{prefix}/{version_id}/git-sync/retry", json={"operation": "save"})
                    for version_id in (foreign_id, unknown_id)
                ]
                assert [(r.status_code, r.json()) for r in refusals] == [
                    (404, {"detail": "Version not found"}),
                    (404, {"detail": "Version not found"}),
                ]
                target.assert_not_awaited()
                push.assert_not_called()
                allowed = await client.post(f"{prefix}/{own_id}/git-sync/retry", json={"operation": "save"})
        finally:
            event.remove(ModelVersion, "load", version_loaded)

        assert allowed.status_code == 200, allowed.text
        assert allowed.json()["id"] == str(own_id)
        assert allowed.json()["git_save_status"] == "success"
        assert allowed.json()["git_save_attempts"] == 1
        assert set(loaded_versions) == {own_id}, "retry loaded a foreign version before refusing"
        target.assert_awaited_once()
        push.assert_called_once()
        assert push.call_args.kwargs["update_branch"] is True
        yaml_doc = yaml.safe_load(push.call_args.kwargs["model_yaml"])
        assert yaml_doc["personas"][0]["filters"] == {"@code": " 001 "}

        async with factory() as check:
            history = (await check.execute(select(ModelVersion))).scalars().all()
            assert {v.id for v in history} == {own_id, foreign_id}
            own = next(v for v in history if v.id == own_id)
            foreign = next(v for v in history if v.id == foreign_id)
            assert (own.snapshot_json, own.git_save_attempts, own.git_save_status) == (own_snapshot, 1, "success")
            assert (foreign.snapshot_json, foreign.git_save_attempts, foreign.git_save_status) == (foreign_snapshot, 0, "failure")
            assert await check.scalar(select(Model.deployed_version_id).where(Model.id == model_id)) is None


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_revert_keeps_committed_result_when_git_bookkeeping_lock_fails(tenant_schema_pool):
    """Bug-11381: a real postcommit rollback cannot turn a saved Revert into500."""
    from unittest.mock import AsyncMock, patch
    from fastapi import HTTPException
    from shared.db.models import FactGroup, FactGroupTableBinding, ModelVersion
    from shared.db.model_write_lock_guard import guard_mode, model_write_lock_exempt
    from shared.model_snapshot.serialiser import snapshot_model
    from src.api import versions
    from src.auth.middleware import CurrentUser

    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as seed:
            model_id = await _seed_model(seed)
            model = await seed.get(Model, model_id)
            project_id = model.project_id
            version_id = uuid.uuid4()
            async with model_write_lock_exempt(seed, "test: deployed historical version"):
                connection_id, source_id, table_id, column_id, group_id = [uuid.uuid4() for _ in range(5)]
                seed.add(ProjectConnection(
                    id=connection_id, project_id=project_id, display_name="Source",
                    connection_type="postgresql", encrypted_credentials=_real_source_credentials(),
                ))
                await seed.flush()
                seed.add(DataSource(
                    id=source_id, model_id=model_id, project_connection_id=connection_id,
                    source_type="postgresql", display_name="Source",
                ))
                await seed.flush()
                seed.add(ModelTable(
                    id=table_id, model_id=model_id, source_id=source_id, table_type="fact",
                    physical_name="values", alias="values", display_name="Values",
                ))
                await seed.flush()
                seed.add(ModelColumn(id=column_id, model_table_id=table_id, column_name="value", data_type="numeric"))
                seed.add(FactGroup(id=group_id, model_id=model_id, name="Values", slug="values"))
                await seed.flush()
                seed.add(FactGroupTableBinding(fact_group_id=group_id, model_table_id=table_id))
                seed.add(Measure(model_id=model_id, name="Value", source_column_id=column_id, default_agg="sum"))
                await seed.flush()
                seed.add(ModelVersion(id=version_id, model_id=model_id, version_number=1, snapshot_json=await snapshot_model(model_id, seed), created_by="fixture"))
                await seed.flush()
                model.deployed_version_id = version_id
                model.deploy_epoch = 4
                await seed.commit()
        async def tenant_db(_tenant):
            async with factory() as db:
                db.info["tenant_id"] = _tenant
                yield db
        real_lock = versions.acquire_model_definition_lock
        calls = 0
        async def lock(db, owner):
            nonlocal calls
            calls += 1
            if calls == 1:
                # Commit a policy edit after Revert has loaded the model and
                # before it can acquire the definition lock.
                async with factory() as editor:
                    await real_lock(editor, owner)
                    live_model = await editor.get(Model, owner)
                    live_model.require_persona = True
                    await editor.commit()
            if calls == 2:
                # The acquisition owner's retryable outcome is isolated;
                # _record_git_outcome's real rollback/ORM expiry is not.
                await db.execute(select(Model.id).where(Model.id == owner))
                raise HTTPException(503, "controlled bookkeeping lock timeout")
            await real_lock(db, owner)
        user = CurrentUser(user_id="fixture", tenant_id="fixture", email="admin@example.test", role="tenant_admin", roles=["tenant_admin"])
        with (
            guard_mode("strict"),
            patch.object(versions, "get_tenant_db", tenant_db),
            patch.object(versions, "acquire_model_definition_lock", lock),
            patch.object(versions, "git_target", AsyncMock(return_value=None)),
            patch.object(versions, "_evict_query_router_cache", AsyncMock()),
            patch.object(versions, "emit_webhook", AsyncMock()),
            patch.object(versions, "trigger_predictive_cold_start", AsyncMock()),
            patch.object(versions, "_kick_aggregate_rebuild", lambda *_args: None),
        ):
            async for system_db in versions.get_system_db():
                result = await versions.revert_to_version(
                    project_id, model_id, version_id, versions.RevertBody(confirm=str(version_id)),
                    current_user=user, system_db=system_db,
                )
        assert result["status"] == "ok" and calls == 3
        async with factory() as check:
            model = await check.get(Model, model_id)
            history = (await check.execute(select(ModelVersion).where(ModelVersion.model_id == model_id).order_by(ModelVersion.version_number))).scalars().all()
            assert [version.version_number for version in history] == [1, 2]
            assert model.deployed_version_id == history[-1].id and model.deploy_epoch == 5
            assert model.require_persona is True
            assert history[-1].snapshot_json["require_persona"] is True
            assert history[-1].git_save_status == "unknown"
            assert history[-1].git_deploy_status == "not_configured"


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_postcommit_git_outcome_reacquires_its_model_lock(tenant_schema_pool):
    """Bug-11381: real strict bookkeeping waits for its owner after commit."""
    import asyncio
    from sqlalchemy import update
    from shared.db.models import ModelVersion
    from shared.db.model_write_lock_guard import ModelWriteWithoutLockError, guard_mode, model_write_lock_exempt
    from shared.model_snapshot.yaml_serialiser import YamlCalculatedPeriodUnsupportedError
    from src.api.versions import _git_failure_code, _record_git_outcome
    from tests.integration.lock_wait import wait_for_advisory_waiter

    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as seed:
            model_id = await _seed_model(seed)
            version_id = uuid.uuid4()
            async with model_write_lock_exempt(seed, "test: initial saved version"):
                seed.add(ModelVersion(id=version_id, model_id=model_id, version_number=1, snapshot_json={}, created_by="fixture"))
                await seed.commit()
        async with factory() as holder, factory() as recorder:
            await acquire_model_definition_lock(holder, model_id)
            pid = (await recorder.execute(text("SELECT pg_backend_pid()"))).scalar_one()
            with guard_mode("strict"):
                error = _git_failure_code(YamlCalculatedPeriodUnsupportedError("Unresolved period date"))
                task = asyncio.create_task(_record_git_outcome(
                    recorder, version_id, "save", "failure", error, model_id=model_id,
                ))
                try:
                    await wait_for_advisory_waiter(holder, task, pid)
                    await holder.rollback()
                    assert await asyncio.wait_for(task, 5) is True
                    async with factory() as check:
                        failed = await check.get(ModelVersion, version_id)
                        assert (failed.git_save_status, failed.git_save_error) == ("failure", "yaml_period_date_unsupported")
                    assert await _record_git_outcome(recorder, version_id, "deploy", "not_configured", model_id=model_id) is True
                    assert await _record_git_outcome(recorder, version_id, "save", "unknown", attempts=2, model_id=model_id)
                    assert await _record_git_outcome(holder, version_id, "save", "unknown", attempts=3, model_id=model_id)
                    assert await _record_git_outcome(
                        holder, version_id, "save", "success", model_id=model_id, expected_attempts=3,
                    )
                    assert not await _record_git_outcome(
                        recorder, version_id, "save", "failure", "remote_unavailable",
                        model_id=model_id, expected_attempts=2,
                    )
                    with pytest.raises(ModelWriteWithoutLockError):
                        await recorder.execute(update(ModelVersion).where(ModelVersion.id == version_id).values(git_save_status="failure"))
                    await recorder.rollback()
                finally:
                    if not task.done():
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
        async with factory() as check:
            saved = await check.get(ModelVersion, version_id)
            assert saved.git_save_status == "success"
            assert saved.git_save_attempts == 3 and saved.git_save_error is None
            assert saved.git_deploy_status == "not_configured"


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_definition_drift_refreshes_a_reused_identity_map(tenant_schema_pool):
    """Bug-8604: another session's committed definition is the live authority."""
    from sqlalchemy import update
    from shared.db.models import ModelVersion
    from shared.db.model_write_lock_guard import model_write_lock_exempt
    from shared.deployed_definition_drift import check_deployed_definition_drift
    from shared.model_snapshot.serialiser import snapshot_model

    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as seed:
            async with model_write_lock_exempt(seed, "test: create model with deployed snapshot"):
                model_id = await _seed_model(seed)
                measure = Measure(id=uuid.uuid4(), model_id=model_id, name="Value", default_agg="sum")
                seed.add(measure)
                await seed.flush()
                snapshot = await snapshot_model(model_id, seed)
                version_id = uuid.uuid4()
                seed.add(ModelVersion(id=version_id, model_id=model_id, version_number=1, snapshot_json=snapshot, created_by="fixture"))
                await seed.commit()
        async with factory() as reader:
            cached = (await reader.execute(select(Measure).where(Measure.model_id == model_id))).scalar_one()
            kwargs = dict(model_id=model_id, deployed_version_id=version_id, measure_names=["Value"], grain_names=[])
            unchanged = await check_deployed_definition_drift(reader, **kwargs)
            assert unchanged.checked and not unchanged.has_drift, unchanged.reasons
            async with factory() as writer:
                await acquire_model_definition_lock(writer, model_id)
                await writer.execute(update(Measure).where(Measure.id == cached.id).values(default_agg="max"))
                await writer.commit()
            assert cached.default_agg == "sum"  # the real stale identity-map witness
            changed = await check_deployed_definition_drift(reader, **kwargs)
            assert changed.has_drift
            assert any("Value" in reason or "measure" in reason for reason in changed.reasons)
            assert cached.default_agg == "max"


def _load_scheduler_schema_drift_owner():
    """Load the real scheduler drift owner without colliding with model-service ``src``."""
    path = (
        Path(__file__).resolve().parents[3]
        / "scheduler"
        / "src"
        / "jobs"
        / "schema_drift.py"
    )
    spec = importlib.util.spec_from_file_location(
        "_gateway_work_scheduler_schema_drift", path
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _admit_test_tenant(monkeypatch, tenant: str) -> None:
    """Admit source statements for a test tenant that has no system registry row."""
    import shared.source_executor as source_executor

    registered = source_executor.admit_tenant_statement

    @asynccontextmanager
    async def admit(tenant_id, **kwargs):
        if tenant_id == tenant:
            yield
            return
        async with registered(tenant_id, **kwargs):
            yield

    monkeypatch.setattr(source_executor, "admit_tenant_statement", admit)


def _discover_from_source_catalogue(monkeypatch) -> None:
    """Answer source column discovery from the real source's own catalogue.

    Discovery normally goes through the query router; here the isolated schema
    is the source, so its catalogue gives the types a source proof compares.
    """
    async def current_columns(db, *, table, project_id, current_user):
        schema, name = table.physical_name.split(".", 1)
        rows = (await db.execute(text(
            "SELECT column_name, data_type FROM information_schema.columns "
            "WHERE table_schema = :schema AND table_name = :name"
        ), {"schema": schema, "name": name})).all()
        return {column: {"column_name": column, "data_type": data_type} for column, data_type in rows}

    monkeypatch.setattr(uda_api, "_current_source_columns", current_columns)


def _real_source_credentials() -> bytes:
    parsed = make_url(_DB_URL)
    return encrypt_json({
        "host": parsed.host or "127.0.0.1",
        "port": parsed.port or 5432,
        "database": parsed.database or "",
        "user": parsed.username or "tessallite",
        "password": parsed.password or "",
    })


# ---------------------------------------------------------------------------
# Bug-7980 — snapshot isolation blocks partial observation of a concurrent write
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_repeatable_read_snapshot_does_not_observe_concurrent_commit(tenant_schema_pool):
    """A REPEATABLE READ transaction (the isolation Save's snapshot uses) must
    NOT observe a row a concurrent session commits after the snapshot's first
    read. This is the DB-level guarantee that prevents a Save from stitching
    together pre- and post-write state into a mixed/partial version."""
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as setup:
            model_id = await _seed_model(setup)
            setup.add(
                NamedSet(
                    id=uuid.uuid4(), model_id=model_id, name="A",
                    expression="{[X]}", certification_status="draft",
                )
            )
            await setup.commit()

        # Snapshot session: establish REPEATABLE READ, take the first read.
        async with factory() as snap:
            await snap.connection(
                execution_options={"isolation_level": "REPEATABLE READ"}
            )
            first = (
                await snap.execute(
                    select(NamedSet.name).where(NamedSet.model_id == model_id)
                )
            ).all()
            assert {r[0] for r in first} == {"A"}

            # Concurrent writer commits a NEW named set on another connection.
            async with factory() as writer:
                writer.add(
                    NamedSet(
                        id=uuid.uuid4(), model_id=model_id, name="B",
                        expression="{[Y]}", certification_status="draft",
                    )
                )
                await writer.commit()

            # The snapshot must still see the point-in-time it started with.
            second = (
                await snap.execute(
                    select(NamedSet.name).where(NamedSet.model_id == model_id)
                )
            ).all()
            assert {r[0] for r in second} == {"A"}, (
                "REPEATABLE READ snapshot observed a concurrent commit — "
                "Save could produce a mixed-time version"
            )


# ---------------------------------------------------------------------------
# Bug-7982 — revert restores named-set DEFINITION + preserves GOVERNANCE, atomically
# ---------------------------------------------------------------------------


def _snapshot_with_named_set(model_id: uuid.UUID, ns_id: uuid.UUID) -> dict:
    """A minimal reverted-to snapshot carrying one named set at its v-old
    definition + v-old governance."""
    return {
        "schema_version": 4,
        "model": {"id": str(model_id)},
        "named_sets": [
            {
                "id": str(ns_id),
                "model_id": str(model_id),
                "name": "TopCustomers",
                "expression": "TOPCOUNT({}, 10)",  # OLD definition
                "scope": 1,
                "certification_status": "certified",  # OLD governance (snapshot)
                "owner_user_id": "old-owner",
            }
        ],
    }


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
@pytest.mark.parametrize("restore_action", ["revert", "undeployed-revert", "discard-draft"])
async def test_revert_restores_named_set_definition_but_preserves_governance(
    client, override_auth, monkeypatch, tenant_schema_pool, restore_action,
):
    """Restore keeps effective certification across native and imported history.

    Guards Bug-7982, Bug-16131, Bug-16795, Bug-16798, Bug-16799, Bug-16822,
    Bug-16870, Bug-16884, Bug-16898 and Bug-16911.
    """
    from unittest.mock import AsyncMock

    from shared.db.model_write_lock_guard import guard_mode
    from shared.db.models import FactGroup, FactGroupTableBinding, ModelVersion, UserAccessBinding
    from shared.model_snapshot import consistent_read
    from shared.model_snapshot.project_rehydrator import import_project
    from shared.model_snapshot.project_serialiser import export_project
    from shared.model_snapshot.serialiser import snapshot_model
    from shared.named_list_compiler import compile_definition
    from shared.schemas.pydantic_models import CertifyRequest, DeprecateRequest, NamedSetUpdate
    from src.api import named_set_visibility, named_sets, versions
    from src.auth import rbac
    from src.auth.middleware import CurrentUser, get_current_user
    from src.main import app
    from src.named_set_deploy_resolver import resolve_served_named_sets

    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _):
        viewer = CurrentUser(
            user_id="named-set-viewer", tenant_id=override_auth.tenant_id,
            role="viewer", email="viewer@example.test",
        )
        deprecated_visibility = {
            "matching_draft": True, "matching_shared": True, "different_shared": False, "withdrawn": False,
        }
        members = {"type": "fixedMembers", "dimension": "Region", "members": ["North"]}
        async with factory() as db:
            model_id = await _seed_model(db)
            model = await db.get(Model, model_id)
            project_id = model.project_id
            await acquire_model_definition_lock(db, model_id)
            model.slug = "named_set_model"
            names = {
                "different": ("Different", "draft"),
                "different_shared": ("DifferentShared", "certified"),
                "demoted_different": ("DemotedDifferent", "draft"),
                "edited": ("Edited", "certified"),
                "matching_draft": ("MatchingDraft", "draft"),
                "matching_shared": ("MatchingShared", "draft"),
                "retired": ("Retired", "certified"),
                "withdrawn": ("Withdrawn", "certified"),
                "unpublished": ("Unpublished", "draft"),
                "removed": ("Removed", "certified"),
            }
            ids = {key: uuid.uuid4() for key in names}
            expression = compile_definition(members)
            db.add_all([
                NamedSet(
                    id=ids[key], model_id=model_id, name=name,
                    expression=expression if key in deprecated_visibility else "{}",
                    list_type="fixed" if key in deprecated_visibility else None,
                    builder_definition=members if key in deprecated_visibility else None,
                    description="Saved definition", certification_status=certification, owner_user_id="original",
                )
                for key, (name, certification) in names.items()
            ])
            # Publication validates the definitions, so the measure reads a fact column.
            connection_id, source_id, table_id, column_id, group_id = [uuid.uuid4() for _ in range(5)]
            db.add(ProjectConnection(
                id=connection_id, project_id=project_id, display_name="Source",
                connection_type="postgresql", encrypted_credentials=encrypt_json({}), config={},
            ))
            await db.flush()
            db.add(DataSource(
                id=source_id, model_id=model_id, project_connection_id=connection_id,
                source_type="postgresql", display_name="Source",
            ))
            await db.flush()
            db.add(ModelTable(
                id=table_id, model_id=model_id, source_id=source_id, table_type="fact",
                physical_name="values", alias="values", display_name="Values",
            ))
            await db.flush()
            db.add(ModelColumn(id=column_id, model_table_id=table_id, column_name="value", data_type="numeric"))
            db.add(FactGroup(id=group_id, model_id=model_id, name="Values", slug="values"))
            await db.flush()
            db.add(FactGroupTableBinding(fact_group_id=group_id, model_table_id=table_id))
            db.add(Dimension(model_id=model_id, name="Region"))
            measure = Measure(model_id=model_id, name="Value", source_column_id=column_id, default_agg="count")
            db.add(measure)
            db.add(UserAccessBinding(
                user_identity=override_auth.user_id, project_id=project_id, model_id=model_id, role="admin",
            ))
            db.add(UserAccessBinding(
                user_identity=viewer.user_id, project_id=project_id, model_id=model_id, role="viewer",
            ))
            await db.flush()
            historical = await snapshot_model(model_id, db)
            measure_id = measure.id
            saved = ModelVersion(model_id=model_id, version_number=1, snapshot_json=historical, created_by="fixture")
            db.add(saved)
            measure.name = "RenamedValue"
            for key, certification in (
                ("different", "certified"), ("different_shared", "shared"),
                ("demoted_different", "certified"), ("matching_draft", "draft"),
            ):
                later_definition = await db.get(NamedSet, ids[key])
                later_definition.description = "Later approved definition"
                later_definition.certification_status = certification
            await db.flush()
            current = ModelVersion(
                model_id=model_id, version_number=2,
                snapshot_json=await snapshot_model(model_id, db), created_by="fixture",
            )
            db.add(current)
            await db.flush()
            version_id = saved.id
            model.deployed_version_id = current.id
            await db.commit()

        async def tenant_db(tenant_id):
            async with factory() as db:
                db.info["tenant_id"] = tenant_id
                yield db

        for module in (named_sets, versions, rbac):
            monkeypatch.setattr(module, "get_tenant_db", tenant_db)

        async def snapshot_factory(_tenant_id):
            return factory

        monkeypatch.setattr(consistent_read, "get_tenant_snapshot_session_factory", snapshot_factory)
        monkeypatch.setattr(versions, "git_target", AsyncMock(return_value=None))
        monkeypatch.setattr(versions, "_evict_query_router_cache", AsyncMock())
        monkeypatch.setattr(versions, "emit_webhook", AsyncMock())
        monkeypatch.setattr(versions, "trigger_predictive_cold_start", AsyncMock())
        monkeypatch.setattr(versions, "_kick_aggregate_rebuild", lambda *_: None)
        base = f"/api/v1/projects/{project_id}/models/{model_id}"

        with guard_mode("strict"):
            for key in ("demoted_different", "edited", "withdrawn"):
                response = await client.patch(
                    f"{base}/named-sets/{ids[key]}", json={"description": "Unpublished edit"},
                )
                assert response.status_code == 200, response.text
                assert response.json()["certification_status"] == "draft"
            response = await client.patch(
                f"{base}/named-sets/{ids['matching_shared']}", json={"certification_status": "shared"},
            )
            assert response.status_code == 200, response.text
            assert response.json()["certification_status"] == "shared"
            response = await client.patch(
                f"{base}/named-sets/{ids['matching_draft']}", json={"description": "Saved definition"},
            )
            assert response.status_code == 200, response.text
            await named_sets.certify_named_set(project_id, model_id, ids["matching_draft"], CertifyRequest(), override_auth)
            for key in ("retired", "unpublished"):
                await named_sets.deprecate_named_set(
                    project_id, model_id, ids[key], DeprecateRequest(), override_auth,
                )
            await named_sets.update_named_set(
                project_id, model_id, ids["withdrawn"],
                NamedSetUpdate(certification_status="draft"), override_auth,
            )
            await named_sets.delete_named_set(project_id, model_id, ids["removed"], override_auth)
            async with factory() as db:
                await acquire_model_definition_lock(db, model_id)
                live_set = await db.get(NamedSet, ids["retired"])
                live_set.description, live_set.owner_user_id = "New draft", "current-owner"
                live_set.expression = "{[Customer].[North]}"
                await db.commit()

            response = await client.post(
                f"{base}/versions/{version_id}/revert",
                json={"confirm": str(version_id)},
            )
            assert response.status_code == 200, response.text

        async with factory() as db:
            model = await db.get(Model, model_id)
            assert model.deployed_version_id != version_id
            assert (await db.get(ModelVersion, version_id)).snapshot_json == historical
            assert (await db.get(Measure, measure_id)).name == "Value"
            reverted_version = await db.get(ModelVersion, model.deployed_version_id)
            assert [(row["id"], row["name"]) for row in reverted_version.snapshot_json["measures"]] == [
                (str(measure_id), "Value"),
            ]
            live = list(await db.scalars(select(NamedSet).where(NamedSet.model_id == model_id)))
            by_id = {row.id: row for row in live}
            retired = by_id[ids["retired"]]
            assert (retired.expression, retired.certification_status, retired.owner_user_id) == (
                "{}", "deprecated", "current-owner",
            )
            assert by_id[ids["removed"]].certification_status == "certified"
            for key in ("different", "different_shared", "demoted_different"):
                assert by_id[ids[key]].certification_status == "draft"
            consumer_approval = {
                "Retired": "deprecated", "Removed": "certified", "Edited": "certified", "MatchingShared": "shared",
                "MatchingDraft": "certified",
            }
            all_certification = {
                **consumer_approval, "Withdrawn": "draft", "Unpublished": "deprecated",
                "Different": "draft", "DifferentShared": "draft", "DemotedDifferent": "draft",
            }
            for allow_draft, expected in ((False, consumer_approval), (True, all_certification)):
                served, withheld = await resolve_served_named_sets(db, model, live, allow_draft=allow_draft)
                assert not withheld
                assert {row.named_set.name: row.named_set.certification_status for row in served} == expected
                assert {row.named_set.description for row in served} == {"Saved definition"}

            reverted_version_id = model.deployed_version_id
            reverted_number = (await db.get(ModelVersion, reverted_version_id)).version_number

        compared = await client.get(f"{base}/versions/{version_id}/diff/{reverted_version_id}")
        assert compared.status_code == 200, compared.text
        assert {
            item["id"]: item["changes"]["certification_status"]
            for item in compared.json()["diff"]["named_sets"]["changed"]
        } == {
            str(ids["retired"]): {"from": "certified", "to": "deprecated"},
            str(ids["withdrawn"]): {"from": "certified", "to": "draft"},
            str(ids["unpublished"]): {"from": "draft", "to": "deprecated"},
            str(ids["matching_draft"]): {"from": "draft", "to": "certified"},
            str(ids["matching_shared"]): {"from": "draft", "to": "shared"},
            str(ids["different_shared"]): {"from": "certified", "to": "draft"},
        }
        pending = await client.get(f"{base}/pending-changes")
        assert pending.status_code == 200, pending.text
        no_changes = {"added": [], "removed": [], "changed": []}
        assert pending.json()["saved_undeployed"]["diff"]["named_sets"] == no_changes
        assert all(
            "certification_status" not in item["changes"]
            for item in pending.json()["unsaved"]["diff"]["named_sets"]["changed"]
        )

        if restore_action != "revert":
            response = await client.post(f"/api/v1/projects/{project_id}/models/{model_id}/undeploy")
            assert response.status_code == 200, response.text

        async with factory() as db:
            bundle = await export_project(project_id, db, tenant_slug="fixture", sections={"connections"})
            db.info["tenant_id"] = override_auth.tenant_id
            copy = await import_project(
                bundle, db, project_slug_override="reverted-model-copy", actor=override_auth.user_id,
            )
            copied_project_id = uuid.UUID(copy["project_id"])
            copied_model = await db.scalar(select(Model).where(Model.project_id == copied_project_id))
            copied_version = await db.scalar(select(ModelVersion).where(
                ModelVersion.model_id == copied_model.id, ModelVersion.version_number == reverted_number,
            ))
            assert not copied_version.snapshot_unavailable
            await db.commit()

        response = await client.post(
            f"/api/v1/projects/{copied_project_id}/models/{copied_model.id}/deploy",
            json={"version_id": str(copied_version.id)},
        )
        assert response.status_code == 200, response.text
        async with factory() as db:
            copied_model = await db.get(Model, copied_model.id)
            copied_lists = list(await db.scalars(select(NamedSet).where(NamedSet.model_id == copied_model.id)))
            assert {row.id for row in copied_lists}.isdisjoint(ids.values())
            served, withheld = await resolve_served_named_sets(db, copied_model, copied_lists, allow_draft=True)
            assert not withheld
            assert {row.named_set.name: row.named_set.certification_status for row in served} == all_certification
            assert {row.named_set.description for row in served} == {"Saved definition"}
            served, _ = await resolve_served_named_sets(db, copied_model, copied_lists)
            assert {row.named_set.name for row in served} == consumer_approval.keys()

        restored_states = {}
        for history, target_project, target_model, target_version in (
            ("native", project_id, model_id, reverted_version_id),
            ("imported", copied_project_id, copied_model.id, copied_version.id),
        ):
            base = f"/api/v1/projects/{target_project}/models/{target_model}"
            async with factory() as db:
                matches = await db.execute(select(NamedSet.name, NamedSet.id).where(
                    NamedSet.model_id == target_model,
                    NamedSet.name.in_(("Retired", "Withdrawn", "Removed", "Different")),
                ))
                set_ids = dict(matches.all())

            with guard_mode("strict"):
                response = await client.patch(
                    f"{base}/named-sets/{set_ids['Removed']}", json={"certification_status": "draft"},
                )
                assert response.status_code == 200, response.text
                for name in ("Retired", "Withdrawn"):
                    response = await client.delete(f"{base}/named-sets/{set_ids[name]}")
                    assert response.status_code == 204, response.text

                if restore_action != "revert":
                    if history == "imported":
                        response = await client.post(f"{base}/undeploy")
                        assert response.status_code == 200, response.text
                    response = await client.patch(
                        f"{base}/named-sets/{set_ids['Different']}", json={"description": "Approved draft edit"},
                    )
                    assert response.status_code == 200, response.text
                    response = await client.post(f"{base}/named-sets/{set_ids['Different']}/certify", json={})
                    assert response.status_code == 200, response.text
                    assert response.json()["certification_status"] == "certified"

                if restore_action == "discard-draft":
                    response = await client.post(f"{base}/discard-draft")
                    assert response.status_code == 200, response.text
                    assert response.json()["restored_to_version"] == reverted_number
                    response = await client.post(f"{base}/versions", json={})
                    assert response.status_code == 200, response.text
                    version_to_deploy = response.json()["id"]
                else:
                    response = await client.post(
                        f"{base}/versions/{target_version}/revert", json={"confirm": str(target_version)},
                    )
                    assert response.status_code == 200, response.text
                    async with factory() as db:
                        version_to_deploy = str(await db.scalar(
                            select(ModelVersion.id).where(ModelVersion.model_id == target_model)
                            .order_by(ModelVersion.version_number.desc()).limit(1)
                        ))
                if restore_action != "revert":
                    response = await client.post(f"{base}/deploy", json={"version_id": version_to_deploy})
                    assert response.status_code == 200, response.text

            async with factory() as db:
                model = await db.get(Model, target_model)
                live = [await db.get(NamedSet, list_id) for list_id in set_ids.values()]
                served, withheld = await resolve_served_named_sets(db, model, live)
                assert not withheld
                restored_states[history] = (
                    {row.name: (row.description, row.certification_status) for row in live},
                    {row.named_set.name: row.named_set.certification_status for row in served},
                )

        expected = (
            {
                "Retired": ("Saved definition", "deprecated"),
                "Withdrawn": ("Saved definition", "draft"),
                "Removed": ("Saved definition", "draft"),
                "Different": ("Saved definition", "draft"),
            },
            {"Retired": "deprecated"},
        )
        assert restored_states == {"native": expected, "imported": expected}

        base = f"/api/v1/projects/{project_id}/models/{model_id}"
        for key in deprecated_visibility:
            response = await client.post(f"{base}/named-sets/{ids[key]}/deprecate", json={})
            assert response.status_code == 200, response.text

        async def assert_deprecated_visibility():
            with monkeypatch.context() as scoped:
                scoped.setitem(app.dependency_overrides, get_current_user, lambda: viewer)
                # The model-service gate uses real definitions and PostgreSQL.
                # This fixture has no query-router deployment for the bind probe.
                scoped.setattr(named_set_visibility, "probe_binds", AsyncMock(return_value=True))
                response = await client.get(f"{base}/named-sets", params={"deployed_only": "true"})
                assert response.status_code == 200, response.text
                catalogue = {item["id"]: item["certification_status"] for item in response.json()}
                expected = {key: "deprecated" if eligible else None for key, eligible in deprecated_visibility.items()}
                assert {key: catalogue.get(str(ids[key])) for key in expected} == expected
                for key, eligible in deprecated_visibility.items():
                    preview = await client.post(
                        f"{base}/named-sets/{ids[key]}/preview", params={"deployed_only": "true"},
                    )
                    assert preview.status_code == (200 if eligible else 404), preview.text
                    if eligible:
                        assert [item["key"] for item in preview.json()["items"]] == ["North"]

        await assert_deprecated_visibility()

        async def save_and_deploy():
            response = await client.post(f"{base}/versions", json={})
            assert response.status_code == 200, response.text
            response = await client.post(f"{base}/deploy", json={"version_id": response.json()["id"]})
            assert response.status_code == 200, response.text
            await assert_deprecated_visibility()

        if restore_action == "revert":
            await save_and_deploy()
            async with factory() as db:
                deployed_id = (await db.get(Model, model_id)).deployed_version_id
            response = await client.post(
                f"{base}/versions/{deployed_id}/revert", json={"confirm": str(deployed_id)},
            )
            assert response.status_code == 200, response.text
            await assert_deprecated_visibility()

        # Discard restores the saved definition after Undeploy, including when
        # deprecation happened after the last Save.
        if restore_action == "discard-draft":
            # An administrator approved the current publication while a
            # different definition was in the editor.
            edited_url = f"{base}/named-sets/{ids['matching_draft']}"
            response = await client.patch(edited_url, json={"certification_status": "draft"})
            assert response.status_code == 200, response.text
            response = await client.patch(edited_url, json={"description": "Unpublished edit"})
            assert response.status_code == 200, response.text
            response = await client.post(f"{edited_url}/certify", json={})
            assert response.status_code == 200, response.text
            response = await client.post(f"{edited_url}/deprecate", json={})
            assert response.status_code == 200, response.text
        async with factory() as db:
            saved_deployment = (await db.get(Model, model_id)).deployed_version_id
        response = await client.post(f"{base}/undeploy")
        assert response.status_code == 200, response.text
        response = await client.patch(
            f"{base}/named-sets/{ids['matching_draft']}", json={"description": "Discard this edit"},
        )
        assert response.status_code == 200, response.text
        if restore_action == "undeployed-revert":
            # An approval of a different draft while there is no deployment
            # cannot make this saved definition eligible.
            edited_url = f"{base}/named-sets/{ids['different_shared']}"
            response = await client.patch(edited_url, json={"description": "Separately approved draft"})
            assert response.status_code == 200, response.text
            response = await client.post(f"{edited_url}/certify", json={})
            assert response.status_code == 200, response.text
            response = await client.post(f"{edited_url}/deprecate", json={})
            assert response.status_code == 200, response.text
            matching_url = f"{base}/named-sets/{ids['matching_shared']}"
            response = await client.patch(matching_url, json={"certification_status": "draft"})
            assert response.status_code == 200, response.text
            response = await client.patch(matching_url, json={"certification_status": "shared"})
            assert response.status_code == 200, response.text
            response = await client.post(f"{matching_url}/deprecate", json={})
            assert response.status_code == 200, response.text

            response = await client.post(f"{base}/deploy", json={"version_id": str(saved_deployment)})
            assert response.status_code == 200, response.text
            await assert_deprecated_visibility()
            response = await client.post(f"{base}/undeploy")
            assert response.status_code == 200, response.text
        response = await client.post(f"{base}/discard-draft")
        assert response.status_code == 200, response.text
        await save_and_deploy()

        # A governance decision taken after publication still takes effect.
        await named_sets.certify_named_set(project_id, model_id, ids["withdrawn"], CertifyRequest(), override_auth)
        async with factory() as db:
            model = await db.get(Model, model_id)
            live = await db.get(NamedSet, ids["withdrawn"])
            served, _ = await resolve_served_named_sets(db, model, [live])
            assert [(row.named_set.description, row.named_set.certification_status) for row in served] == [
                ("Saved definition", "certified"),
            ]


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_revert_named_sets_is_atomic_on_failure(tenant_schema_pool):
    """A failure mid-revert must leave NO split state: the whole rehydrate is
    one transaction, so on rollback the live named set keeps its ORIGINAL
    definition and governance — never a half-reverted mix."""
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as s:
            model_id = await _seed_model(s)
            ns_id = uuid.uuid4()
            s.add(
                NamedSet(
                    id=ns_id, model_id=model_id, name="TopCustomers",
                    expression="TOPCOUNT([Customer], 25)",  # live/original
                    scope=1, certification_status="deprecated",
                    owner_user_id="new-owner",
                )
            )
            await s.commit()

        snapshot = _snapshot_with_named_set(model_id, ns_id)
        async with factory() as s:
            await rehydrate_into_live(
                model_id, snapshot, s,
                preserve_aggregates=True, preserve_pockets=True,
                restore_governance=False,
                actor="test",
            )
            # Simulate a failure AFTER the named-set rewrite but BEFORE commit.
            await s.rollback()

        async with factory() as s:
            ns = (
                await s.execute(select(NamedSet).where(NamedSet.id == ns_id))
            ).scalar_one()
            # Original state fully intact — the aborted revert left no mix.
            assert ns.expression == "TOPCOUNT([Customer], 25)"
            assert ns.certification_status == "deprecated"
            assert ns.owner_user_id == "new-owner"


# ---------------------------------------------------------------------------
# Bug-7982 #1 — definition/governance writers share the revert advisory lock
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_model_definition_lock_is_mutually_exclusive(tenant_schema_pool):
    """Two sessions on the SAME per-model advisory key must exclude each other,
    while different models' keys do not contend. This is the primitive that
    stops a concurrent named-set governance write from committing between a
    revert's governance capture and its commit (which would be silently lost).
    Uses ``pg_try_advisory_xact_lock`` (non-blocking) for a deterministic proof;
    the key is a pure hash of the model UUID, so no rows are needed."""
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        model_id = uuid.uuid4()
        other_model_id = uuid.uuid4()

        async with factory() as holder:
            # Holder acquires the lock and keeps its transaction open.
            await acquire_model_definition_lock(holder, model_id)

            async with factory() as contender:
                got_same = (
                    await contender.execute(
                        text("SELECT pg_try_advisory_xact_lock(:k)"),
                        {"k": model_advisory_lock_key(model_id)},
                    )
                ).scalar()
                got_other = (
                    await contender.execute(
                        text("SELECT pg_try_advisory_xact_lock(:k)"),
                        {"k": model_advisory_lock_key(other_model_id)},
                    )
                ).scalar()
                # Same model → blocked by the holder; different model → free.
                assert got_same is False, (
                    "a writer could acquire the lock a revert already holds — "
                    "a concurrent governance change would not serialize"
                )
                assert got_other is True
                await contender.rollback()

            await holder.rollback()


# ---------------------------------------------------------------------------
# Bug-7982 #2 — revert preserves named-set version history + usage
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_revert_preserves_named_set_history_and_usage(tenant_schema_pool):
    """A model revert must NOT irreversibly wipe a surviving named set's edit
    history (NamedSetVersion) or Excel usage telemetry (NamedSetUsage) via the
    parent-delete cascade."""
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as s:
            model_id = await _seed_model(s)
            ns_id = uuid.uuid4()
            s.add(
                NamedSet(
                    id=ns_id, model_id=model_id, name="Keep",
                    expression="{}", scope=1,
                    certification_status="draft",
                )
            )
            await s.flush()
            s.add(
                NamedSetVersion(
                    id=uuid.uuid4(), named_set_id=ns_id, version_number=1,
                    change_summary="Created", snapshot={"expression": "{}"},
                )
            )
            s.add(
                NamedSetUsage(
                    id=uuid.uuid4(), named_set_id=ns_id, usage_type="cell",
                    workbook_id="wb1",
                )
            )
            await s.commit()

        # Reverted-to snapshot carries the same named set (same id).
        snapshot = {
            "schema_version": 4,
            "model": {"id": str(model_id)},
            "named_sets": [{
                "id": str(ns_id), "model_id": str(model_id), "name": "Keep",
                "expression": "{}", "scope": 1,
                "certification_status": "draft",
            }],
        }
        async with factory() as s:
            await rehydrate_into_live(
                model_id, snapshot, s,
                preserve_aggregates=True, preserve_pockets=True,
                restore_governance=False,
                actor="test",
            )
            await s.commit()

        async with factory() as s:
            vcount = (
                await s.execute(
                    select(NamedSetVersion).where(
                        NamedSetVersion.named_set_id == ns_id
                    )
                )
            ).scalars().all()
            ucount = (
                await s.execute(
                    select(NamedSetUsage).where(
                        NamedSetUsage.named_set_id == ns_id
                    )
                )
            ).scalars().all()
            assert len(vcount) == 1, "revert wiped named-set version history"
            assert len(ucount) == 1, "revert wiped named-set usage telemetry"


# ---------------------------------------------------------------------------
# Bug-7982 #3 — cyclic replacement graph round-trips through rehydration
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_cyclic_replacement_round_trips_through_rehydration(tenant_schema_pool):
    """A valid two-cycle replacement graph (A<->B) must survive rehydration on
    the import path (restore_governance=True) instead of being silently erased."""
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as s:
            model_id = await _seed_model(s)
            await s.commit()

        a, b = uuid.uuid4(), uuid.uuid4()
        snapshot = {
            "schema_version": 4,
            "model": {"id": str(model_id)},
            "named_sets": [
                {"id": str(a), "model_id": str(model_id), "name": "A",
                 "expression": "{}", "scope": 1,
                 "certification_status": "deprecated", "replacement_id": str(b)},
                {"id": str(b), "model_id": str(model_id), "name": "B",
                 "expression": "{}", "scope": 1,
                 "certification_status": "deprecated", "replacement_id": str(a)},
            ],
        }
        async with factory() as s:
            await rehydrate_into_live(
                model_id, snapshot, s,
                actor="test",
            )
            await s.commit()

        async with factory() as s:
            rows = {
                r.id: r.replacement_id
                for r in (
                    await s.execute(
                        select(NamedSet).where(NamedSet.model_id == model_id)
                    )
                ).scalars().all()
            }
            assert rows[a] == b, "A->B replacement erased on rehydration"
            assert rows[b] == a, "B->A replacement erased on rehydration"


# ---------------------------------------------------------------------------
# Bug-7982 (opus5 findings 2 & 3) — the SAME fixes generalised to KPIs
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_revert_preserves_all_kpi_cascade_children(tenant_schema_pool):
    """A model revert must NOT wipe ANY of a surviving KPI's cascade children:
    edit history (KPIVersion), usage telemetry (KPIUsage), snapshot history
    (KPISnapshot — composite normalisation reads it), or the $KPIs serving cache
    (KPILatest — the gateway serves $KPIs exclusively from it)."""
    from shared.db.models import KPILatest, KPISnapshot

    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as s:
            model_id = await _seed_model(s)
            kpi_id = uuid.uuid4()
            s.add(KPI(id=kpi_id, model_id=model_id, name="Revenue"))
            await s.flush()
            s.add(
                KPIVersion(
                    id=uuid.uuid4(), kpi_id=kpi_id, version_number=1,
                    change_summary="Created", snapshot={"name": "Revenue"},
                )
            )
            s.add(
                KPIUsage(
                    id=uuid.uuid4(), kpi_id=kpi_id, usage_type="cell",
                    workbook_id="wb1",
                )
            )
            s.add(KPISnapshot(id=uuid.uuid4(), kpi_id=kpi_id, value=42.0))
            s.add(
                KPILatest(
                    id=uuid.uuid4(), model_id=model_id, kpi_id=kpi_id,
                    kpi_name="Revenue", value=42.0,
                )
            )
            await s.commit()

        snapshot = {
            "schema_version": 4,
            "model": {"id": str(model_id)},
            "kpis": [{"id": str(kpi_id), "model_id": str(model_id), "name": "Revenue"}],
        }
        async with factory() as s:
            await rehydrate_into_live(
                model_id, snapshot, s,
                preserve_aggregates=True, preserve_pockets=True,
                restore_governance=False,
                actor="test",
            )
            await s.commit()

        async with factory() as s:
            async def _count(model_cls, col):
                return len((
                    await s.execute(select(model_cls).where(col == kpi_id))
                ).scalars().all())

            assert await _count(KPIVersion, KPIVersion.kpi_id) == 1, "wiped KPI version history"
            assert await _count(KPIUsage, KPIUsage.kpi_id) == 1, "wiped KPI usage telemetry"
            assert await _count(KPISnapshot, KPISnapshot.kpi_id) == 1, "wiped KPI snapshot history"
            assert await _count(KPILatest, KPILatest.kpi_id) == 1, "wiped $KPIs serving cache (KPILatest)"


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_cyclic_kpi_replacement_round_trips_through_rehydration(tenant_schema_pool):
    """A valid two-cycle KPI replacement graph (A<->B) must survive rehydration
    on the import path instead of being silently erased."""
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as s:
            model_id = await _seed_model(s)
            await s.commit()

        a, b = uuid.uuid4(), uuid.uuid4()
        snapshot = {
            "schema_version": 4,
            "model": {"id": str(model_id)},
            "kpis": [
                {"id": str(a), "model_id": str(model_id), "name": "Margin",
                 "certification_status": "deprecated", "replacement_id": str(b)},
                {"id": str(b), "model_id": str(model_id), "name": "Margin v2",
                 "certification_status": "deprecated", "replacement_id": str(a)},
            ],
        }
        async with factory() as s:
            await rehydrate_into_live(
                model_id, snapshot, s,
                actor="test",
            )
            await s.commit()

        async with factory() as s:
            rows = {
                r.id: r.replacement_id
                for r in (
                    await s.execute(select(KPI).where(KPI.model_id == model_id))
                ).scalars().all()
            }
            assert rows[a] == b, "KPI A->B replacement erased on rehydration"
            assert rows[b] == a, "KPI B->A replacement erased on rehydration"


# ---------------------------------------------------------------------------
# Bug-7982 (Codex re-gate residual 2) — KPILatest deploy-epoch binding: a stale
# cached value is WITHHELD after a definition-changing revert (no wrong number)
# ---------------------------------------------------------------------------


def _served_kpi_values(rows):
    return {r[0].kpi_id: r[0].value for r in rows}


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_stale_kpi_latest_is_withheld_after_revert_bumps_epoch(tenant_schema_pool):
    """The $KPIs serve predicate must serve a kpi_latest value ONLY when it was
    evaluated for the model's CURRENT deploy epoch. A revert bumps deploy_epoch,
    so a value computed under the old definition (old epoch) must NOT be served —
    otherwise a reverted KPI serves the wrong number. Replicates the exact
    query-router serve predicate (routes.py $KPIs path)."""
    from decimal import Decimal

    from shared.db.models import KPI, KPILatest, Model as _M

    async def _serve(s, model_id):
        # EXACT predicate from query-router routes.py $KPIs serve path.
        res = await s.execute(
            select(KPILatest, KPI)
            .join(KPI, KPI.id == KPILatest.kpi_id)
            .join(_M, _M.id == KPI.model_id)
            .where(KPILatest.model_id == model_id)
            .where(KPI.is_deployed.is_(True))
            .where(_M.deployed_version_id.is_not(None))
            .where(KPILatest.evaluated_for_epoch == _M.deploy_epoch)
        )
        return _served_kpi_values(res.all())

    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as s:
            model_id = await _seed_model(s)
            model = await s.get(_M, model_id)
            # Deployed model at epoch 5.
            deployed_v = uuid.uuid4()
            model.deployed_version_id = deployed_v
            model.deploy_epoch = 5
            kpi_id = uuid.uuid4()
            s.add(KPI(id=kpi_id, model_id=model_id, name="Revenue", is_deployed=True))
            await s.flush()
            # Cached value 100, evaluated for epoch 5 (the current deploy).
            s.add(KPILatest(
                id=uuid.uuid4(), model_id=model_id, kpi_id=kpi_id,
                kpi_name="Revenue", value=Decimal("100"),
                evaluated_for_version_id=deployed_v, evaluated_for_epoch=5,
            ))
            await s.commit()

        # Before any revert: the value is served (epoch matches).
        async with factory() as s:
            served = await _serve(s, model_id)
            assert served.get(kpi_id) == Decimal("100"), "fresh value should serve"

        # A definition-changing revert bumps deploy_epoch (Bug-7140) but the
        # kpi_latest row still carries the OLD epoch (5).
        async with factory() as s:
            model = await s.get(_M, model_id)
            model.deploy_epoch = 6
            await s.commit()

        # Now the stale value MUST be withheld (epoch 5 != current epoch 6) — the
        # reverted KPI serves NO stale number until re-evaluation repopulates it.
        async with factory() as s:
            served = await _serve(s, model_id)
            assert kpi_id not in served, (
                "stale kpi_latest (old epoch) was served after a revert — "
                "mixed-version wrong number"
            )


# ---------------------------------------------------------------------------
# Bug-7982 completion round — wrong-number stamp-timing: KPILatest must be
# stamped with the epoch that was current when EVALUATION STARTED, not the
# epoch re-read fresh at WRITE time
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_mid_evaluation_revert_does_not_serve_stale_value(tenant_schema_pool):
    """A revert can commit and bump ``deploy_epoch`` WHILE a KPI evaluation
    (evaluate-batch / the scheduler sweep) is in flight. The value the
    evaluation computed was evaluated under the OLD definition, so the
    ``kpi_latest`` write MUST be stamped with the epoch that was current when
    evaluation STARTED — captured once, up front, and threaded through
    unchanged (see ``kpis.py`` ``evaluate_batch`` / ``sweep.py``
    ``_snapshot_tenant``) — never re-derived by re-reading ``Model.deploy_epoch``
    at write time, which could already observe the concurrent revert's new
    epoch and mislabel a stale value as current.

    This test calls the REAL production write path (``_upsert_kpi_latest_batch``)
    against a real Postgres row, simulating the exact race: capture the
    epoch/version (as evaluate_batch does at the top of the request), THEN let
    a revert commit and bump the epoch (simulating the revert landing while the
    evaluation HTTP call / measure resolution is still running), THEN perform
    the write using the epoch captured BEFORE the revert. The $KPIs serve
    predicate must withhold the resulting row.

    Mutation check: reverting the stamp-timing fix (making
    ``_upsert_kpi_latest_batch`` re-read ``Model.deploy_epoch`` fresh from the DB
    instead of using the caller-supplied ``eval_epoch``) makes this test FAIL —
    the late fresh read observes the post-revert epoch (6), which then MATCHES
    the model's current epoch, so the stale (epoch-5) value would be wrongly
    SERVED instead of withheld.
    """
    import types as _types
    from decimal import Decimal

    from shared.db.models import KPI, KPILatest, Model as _M
    from shared.schemas.pydantic_models import KPIEvaluateResponse
    from src.api.kpi_latest import _upsert_kpi_latest_batch

    async def _serve(s, model_id):
        # Same predicate as the query-router $KPIs serve path / the residual-2
        # test above.
        res = await s.execute(
            select(KPILatest, KPI)
            .join(KPI, KPI.id == KPILatest.kpi_id)
            .join(_M, _M.id == KPI.model_id)
            .where(KPILatest.model_id == model_id)
            .where(KPI.is_deployed.is_(True))
            .where(_M.deployed_version_id.is_not(None))
            .where(KPILatest.evaluated_for_epoch == _M.deploy_epoch)
        )
        return _served_kpi_values(res.all())

    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as s:
            model_id = await _seed_model(s)
            model = await s.get(_M, model_id)
            deployed_v = uuid.uuid4()
            model.deployed_version_id = deployed_v
            model.deploy_epoch = 5
            kpi_id = uuid.uuid4()
            s.add(KPI(id=kpi_id, model_id=model_id, name="Revenue", is_deployed=True))
            await s.commit()

        # --- "evaluate_batch" starts: capture the epoch/version binding up
        # front, exactly as the real handler does, BEFORE anything else runs.
        async with factory() as s:
            model = await s.get(_M, model_id)
            eval_version_id_at_start = model.deployed_version_id
            eval_epoch_at_start = model.deploy_epoch
        assert eval_epoch_at_start == 5

        # --- Meanwhile, a revert commits and bumps the epoch WHILE the
        # evaluation above is (conceptually) still running its measure
        # resolution / query-router calls.
        async with factory() as s:
            model = await s.get(_M, model_id)
            model.deploy_epoch = 6
            await s.commit()

        # --- The evaluation finishes and writes its result, using the epoch it
        # captured BEFORE the revert — the real _upsert_kpi_latest_batch call
        # evaluate_batch makes at the end of the request.
        async with factory() as s:
            kpi_objs = {kpi_id: _types.SimpleNamespace(name="Revenue")}
            result_map = {
                kpi_id: KPIEvaluateResponse(
                    kpi_id=kpi_id, value=100.0, target=None, status=0,
                    status_label=None, trend_pct=None, formatted_value="100",
                )
            }
            await _upsert_kpi_latest_batch(
                s, model_id, kpi_objs, result_map,
                eval_version_id=eval_version_id_at_start,
                eval_epoch=eval_epoch_at_start,
            )

        # Sanity: the row landed, stamped with the STALE (pre-revert) epoch —
        # proves the withhold below is the epoch gate, not a missing row.
        async with factory() as s:
            row = (
                await s.execute(select(KPILatest).where(KPILatest.kpi_id == kpi_id))
            ).scalar_one()
            assert row.evaluated_for_epoch == 5
            assert float(row.value) == 100.0

        # The $KPIs serve predicate must WITHHOLD this value: it was computed
        # under epoch 5 (before the revert), but the model is now at epoch 6.
        async with factory() as s:
            served = await _serve(s, model_id)
            assert kpi_id not in served, (
                "a value computed BEFORE a mid-flight revert was served after "
                "the revert bumped deploy_epoch — wrong-number stamp-timing bug"
            )


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_slow_stale_evaluation_cannot_clobber_a_fresher_published_value(tenant_schema_pool):
    """opus5 completion-round finding 2.5 (epoch monotonicity): capturing the
    epoch at evaluation START (residual to the stamp-timing fix above) opens a
    NEW availability race against the post-deploy re-eval trigger
    (``kpi_reeval_trigger.py``): a SLOW evaluation started under the OLD epoch
    can still be in flight when a deploy bumps the epoch and the trigger's
    FAST re-evaluation already published a fresh, servable row under the NEW
    epoch. If the slow write then applies unconditionally, it overwrites the
    fresh row with a stale epoch — ``$KPIs`` regresses from serving a correct
    number to serving NOTHING until the next hourly sweep.

    ``_upsert_kpi_latest_batch`` must refuse to regress a published row to an
    OLDER epoch: a write whose ``eval_epoch`` is older than what is already
    published is suppressed (the newer row survives untouched); a write whose
    ``eval_epoch`` is the same or newer still applies normally.

    Mutation check: dropping the ``where=`` monotonicity clause on the
    ``on_conflict_do_update`` makes the "stale write suppressed" assertion
    below fail — the stale write would unconditionally overwrite the fresh
    row instead.
    """
    import types

    from shared.db.models import KPI, KPILatest, Model as _M
    from shared.schemas.pydantic_models import KPIEvaluateResponse
    from src.api.kpi_latest import _upsert_kpi_latest_batch

    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as s:
            model_id = await _seed_model(s)
            model = await s.get(_M, model_id)
            deployed_v = uuid.uuid4()
            model.deployed_version_id = deployed_v
            model.deploy_epoch = 6
            kpi_id = uuid.uuid4()
            s.add(KPI(id=kpi_id, model_id=model_id, name="Revenue", is_deployed=True))
            await s.commit()

        # The post-deploy trigger's FAST re-evaluation already published a
        # fresh, servable value under the CURRENT epoch (6).
        async with factory() as s:
            kpi_objs = {kpi_id: types.SimpleNamespace(name="Revenue")}
            fresh = {
                kpi_id: KPIEvaluateResponse(
                    kpi_id=kpi_id, value=200.0, target=None, status=0,
                    status_label=None, trend_pct=None, formatted_value="200",
                )
            }
            await _upsert_kpi_latest_batch(
                s, model_id, kpi_objs, fresh,
                eval_version_id=deployed_v, eval_epoch=6,
            )

        # A SLOW evaluation that started back under epoch 5 (before the
        # deploy) now finishes and tries to write its stale result.
        async with factory() as s:
            kpi_objs = {kpi_id: types.SimpleNamespace(name="Revenue")}
            stale = {
                kpi_id: KPIEvaluateResponse(
                    kpi_id=kpi_id, value=100.0, target=None, status=0,
                    status_label=None, trend_pct=None, formatted_value="100",
                )
            }
            await _upsert_kpi_latest_batch(
                s, model_id, kpi_objs, stale,
                eval_version_id=uuid.uuid4(), eval_epoch=5,
            )

        # The fresh (epoch 6) row must SURVIVE untouched — the stale (epoch 5)
        # write must have been suppressed, not applied.
        async with factory() as s:
            row = (
                await s.execute(select(KPILatest).where(KPILatest.kpi_id == kpi_id))
            ).scalar_one()
            assert row.evaluated_for_epoch == 6, (
                "a stale (older-epoch) evaluation clobbered a fresher "
                "published row — the epoch monotonicity guard did not fire"
            )
            assert float(row.value) == 200.0, (
                "the fresh published value was overwritten by a stale write"
            )

        # A write at the SAME-or-NEWER epoch must still apply normally.
        async with factory() as s:
            kpi_objs = {kpi_id: types.SimpleNamespace(name="Revenue")}
            newer = {
                kpi_id: KPIEvaluateResponse(
                    kpi_id=kpi_id, value=300.0, target=None, status=0,
                    status_label=None, trend_pct=None, formatted_value="300",
                )
            }
            await _upsert_kpi_latest_batch(
                s, model_id, kpi_objs, newer,
                eval_version_id=uuid.uuid4(), eval_epoch=6,
            )

        async with factory() as s:
            row = (
                await s.execute(select(KPILatest).where(KPILatest.kpi_id == kpi_id))
            ).scalar_one()
            assert row.evaluated_for_epoch == 6
            assert float(row.value) == 300.0, (
                "a same-epoch write must still be applied normally, not "
                "over-suppressed by the monotonicity guard"
            )


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_revert_clears_a_field_added_after_the_snapshot(tenant_schema_pool):
    """opus5 R3 finding 1: an in-place revert must restore a definition column to
    NULL when the reverted-to snapshot has it NULL — otherwise a field ADDED in a
    later version survives the revert (a stale/wrong governed value on $KPIs)."""
    from decimal import Decimal

    from shared.db.models import KPI

    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as s:
            model_id = await _seed_model(s)
            kpi_id = uuid.uuid4()
            # Live (v2) state: a target was ADDED after the snapshot.
            s.add(KPI(
                id=kpi_id, model_id=model_id, name="Profit",
                description="v2 note", target_type="static",
                target_value=Decimal("1000"),
            ))
            await s.commit()

        # Reverted-to (v1) snapshot: full row but target_type / target_value /
        # description are absent (were NULL at v1). A complete serialiser snapshot
        # carries all NOT-NULL columns; here we give the NOT-NULL ones and omit
        # the nullable v2 additions.
        snapshot = {
            "schema_version": 4,
            "model": {"id": str(model_id)},
            "kpis": [{
                "id": str(kpi_id), "model_id": str(model_id), "name": "Profit",
                # nullable v2 fields intentionally absent -> must revert to NULL
            }],
        }
        async with factory() as s:
            await rehydrate_into_live(
                model_id, snapshot, s,
                preserve_aggregates=True, preserve_pockets=True,
                restore_governance=False,
                actor="test",
            )
            await s.commit()

        async with factory() as s:
            kpi = (await s.execute(select(KPI).where(KPI.id == kpi_id))).scalar_one()
            assert kpi.target_type is None, "revert did not clear target_type"
            assert kpi.target_value is None, "revert did not clear target_value"
            assert kpi.description is None, "revert did not clear description"
            # NOT-NULL defaults are untouched (never NULLed).
            assert kpi.direction is not None


# ---------------------------------------------------------------------------
# Bug-7982 completion round item 4 — bounded lock-wait timeout (opus5 finding
# 4.7: this live-DB test belongs in tests/integration/ per the CLAUDE.md test
# taxonomy, not bundled under a blanket ``pytest.mark.unit`` in a mock-based
# unit test file; moved here from test_model_lock_timeout.py, which keeps only
# its pure-mock unit tests).
# ---------------------------------------------------------------------------


@asynccontextmanager
async def _lock_test_engine(schema_pool):
    """A dedicated engine for the lock-timeout race test.

    NullPool: two DISTINCT physical connections for the holder/waiter
    sessions, so the elapsed-time assertion below cannot be confused by a
    pool-checkout wait (this test's own history: a pydantic-settings
    env-caching quirk once produced an elapsed time close to the DEFAULT
    30s pool_timeout, which looked identical to "the fix isn't working"
    until traced to the settings cache, not pooling — NullPool removes that
    ambiguity entirely regardless of cause).
    """
    from sqlalchemy.pool import NullPool

    # Bug-12089: the lock owner also reads tenant project/model metadata.
    # Keep the real tenant schema and two unpooled physical connections.
    async with _isolated_schema(pool=schema_pool, tables=("models",)) as (_, schema):
        engine = create_async_engine(
            _DB_URL, future=True, poolclass=NullPool,
            connect_args={"server_settings": {"search_path": schema}},
        )
        try:
            yield engine
        finally:
            await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_second_writer_fails_fast_instead_of_hanging(monkeypatch, tenant_schema_pool):
    """A holder keeps the lock open (simulating calendar.py's DDL-in-flight
    window); a second writer configured with a short lock_timeout must fail
    fast with HTTP 503 rather than hang until the holder's transaction ends.

    Mutation check: removing the lock_timeout (reverting to the bare
    ``pg_advisory_xact_lock`` call with no bound) makes the second writer BLOCK
    until the holder's transaction ends instead of failing fast — this test
    would then hang / time out instead of completing quickly.

    Patches ``get_settings`` directly (rather than the
    ``MODEL_DEFINITION_LOCK_TIMEOUT_SECONDS`` env var) — pydantic-settings can
    cache its environment read across ``Settings()`` instantiations within a
    process, so an env-var monkeypatch set after other tests have already
    triggered a ``Settings()`` build is not reliably observed; patching the
    accessor the implementation actually calls is deterministic.

    Bug-7982 R7: the target is ``shared.db.model_lock`` — R6 moved the
    implementation there and left ``src.api._model_lock`` a pure re-export shim
    with no ``get_settings`` attribute, so this test had been raising
    AttributeError at setup ever since and never reached the contention it
    claims to prove. It was not caught because that round ran only its own new
    test file, not the whole integration directory.
    """
    import time
    import types

    from fastapi import HTTPException
    from shared.db import model_lock as _model_lock_impl

    monkeypatch.setattr(
        _model_lock_impl,
        "get_settings",
        lambda: types.SimpleNamespace(MODEL_DEFINITION_LOCK_TIMEOUT_SECONDS=1),
    )

    model_id = uuid.uuid4()

    async with _lock_test_engine(tenant_schema_pool) as engine:
        factory = async_sessionmaker(engine, expire_on_commit=False)

        # Holder: acquires the lock and keeps the transaction open (never
        # commits/rolls back during the test), simulating a slow DDL call.
        holder = factory()
        try:
            await acquire_model_definition_lock(holder, model_id)
            # Second writer: same model, short timeout — must fail fast.
            waiter = factory()
            start = time.monotonic()
            with pytest.raises(HTTPException) as exc_info:
                await acquire_model_definition_lock(waiter, model_id)
            elapsed = time.monotonic() - start

            assert exc_info.value.status_code == 503
            # Failed fast (well under a lazy/hanging wait) — bounded by the
            # 1s configured timeout plus reasonable scheduling slack.
            assert elapsed < 10.0
            await waiter.rollback()
            await waiter.close()
        finally:
            await holder.rollback()
            await holder.close()


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_uda_update_refreshes_transitive_refs_and_drift_health(monkeypatch):
    """MAIN-06 / Bug-10694: an upstream edit refreshes persisted closure refs.

    The API update and scheduler drift owner both use real PostgreSQL sessions,
    the source table is introspected over the normal connector path, and source
    drift is repaired through the actual API. The isolated schema is dropped
    by the existing fixture on exit.
    """
    from shared.db.model_lock import acquire_model_definition_lock as real_lock

    scheduler_drift = _load_scheduler_schema_drift_owner()
    monkeypatch.setattr(uda_api, "acquire_model_definition_lock", real_lock)
    monkeypatch.setattr(scheduler_drift, "acquire_model_definition_lock", real_lock)
    source_probe_calls = []

    async def source_table_exists(
        qualified_name, connection, *, model_id, source_id, tenant_id, **_kwargs
    ):
        # The test exercises drift/remediation after trusted introspection; the
        # routed query-router existence probe is a separate service boundary.
        source_probe_calls.append(
            (qualified_name, connection, model_id, source_id, tenant_id)
        )
        return None

    monkeypatch.setattr(
        scheduler_drift, "verify_source_table_exists", source_table_exists
    )

    async def no_external_notification(*_args, **_kwargs):
        return None

    monkeypatch.setattr(scheduler_drift, "emit_webhook", no_external_notification)
    from shared.alerting import dispatcher
    monkeypatch.setattr(dispatcher, "dispatch_alert", no_external_notification)

    async def tenant_db(_tenant_id):
        async with factory() as session:
            yield session

    monkeypatch.setattr(uda_api, "get_tenant_db", tenant_db)

    async with _isolated_schema() as (factory, schema):
        project_id = uuid.uuid4()
        model_id = uuid.uuid4()
        connection_id = uuid.uuid4()
        source_id = uuid.uuid4()
        table_id = uuid.uuid4()
        id_id, x_id, y_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        a_id, b_id, c_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()

        async with factory() as db:
            # This table is both the tenant fixture and the real PostgreSQL
            # source that schema_drift discovers through source_introspection.
            await db.execute(text(
                f'CREATE TABLE "{schema}"."fact" '
                '(id integer, x integer, y integer)'
            ))
            db.add(Project(
                id=project_id,
                slug=f"uda10694-{project_id.hex[:8]}",
                display_name="UDA dependency drift",
            ))
            await db.flush()
            # Acquire before persisting the model definition and its children.
            await real_lock(db, model_id)
            db.add(Model(
                id=model_id,
                project_id=project_id,
                slug=f"uda10694m-{model_id.hex[:8]}",
                display_name="UDA dependency drift",
                seed=uuid.uuid4().hex,
            ))
            await db.flush()
            db.add(ProjectConnection(
                id=connection_id,
                project_id=project_id,
                display_name="isolated PostgreSQL source",
                connection_type="postgresql",
                encrypted_credentials=_real_source_credentials(),
                config={"schema": schema},
            ))
            db.add(DataSource(
                id=source_id,
                model_id=model_id,
                project_connection_id=connection_id,
                source_type="postgresql",
                display_name="isolated source",
                default_schema=schema,
                config={},
            ))
            await db.flush()
            db.add(ModelTable(
                id=table_id,
                model_id=model_id,
                source_id=source_id,
                table_type="fact",
                physical_name=f"{schema}.fact",
                alias="fact",
                display_name="Fact",
            ))
            await db.flush()
            db.add_all([
                ModelColumn(
                    id=id_id, model_table_id=table_id, column_name="id",
                    data_type="integer", is_nullable=True,
                ),
                ModelColumn(
                    id=x_id, model_table_id=table_id, column_name="x",
                    data_type="integer", is_nullable=True,
                ),
                ModelColumn(
                    id=y_id, model_table_id=table_id, column_name="y",
                    data_type="integer", is_nullable=True,
                ),
                UserDefinedAttribute(
                    id=a_id, model_id=model_id, table_id=table_id,
                    name="A", expression="x", output_data_type="integer",
                    validated=True,
                ),
                UserDefinedAttribute(
                    id=b_id, model_id=model_id, table_id=table_id,
                    name="B", expression="A + 1", output_data_type="integer",
                    validated=True,
                ),
                UserDefinedAttribute(
                    id=c_id, model_id=model_id, table_id=table_id,
                    name="C", expression="B + 1", output_data_type="integer",
                    validated=True,
                ),
            ])
            await db.flush()
            db.add_all([
                Dimension(
                    id=uuid.uuid4(), model_id=model_id, name="C dimension",
                    user_defined_attribute_id=c_id,
                ),
                Measure(
                    id=uuid.uuid4(), model_id=model_id, name="C measure",
                    user_defined_attribute_id=c_id, data_type="integer",
                    default_agg="sum",
                ),
                UserDefinedAttributeColumnRef(attribute_id=a_id, column_id=x_id),
                UserDefinedAttributeColumnRef(attribute_id=b_id, column_id=x_id),
                UserDefinedAttributeColumnRef(attribute_id=c_id, column_id=x_id),
            ])
            await db.commit()

        current_user = types.SimpleNamespace(tenant_id=f"uda10694-{project_id.hex[:8]}")
        _admit_test_tenant(monkeypatch, current_user.tenant_id)
        _discover_from_source_catalogue(monkeypatch)

        async def update_a(expression):
            return await uda_api.update_user_defined_attribute(
                project_id=project_id,
                model_id=model_id,
                table_id=table_id,
                attr_id=a_id,
                body=UserDefinedAttributeUpdate(expression=expression),
                current_user=current_user,
            )

        async def refs_and_health():
            async with factory() as db:
                rows = (
                    await db.execute(
                        select(UserDefinedAttribute.name, ModelColumn.column_name)
                        .join(
                            UserDefinedAttributeColumnRef,
                            UserDefinedAttributeColumnRef.attribute_id
                            == UserDefinedAttribute.id,
                        )
                        .join(
                            ModelColumn,
                            ModelColumn.id == UserDefinedAttributeColumnRef.column_id,
                        )
                        .where(UserDefinedAttribute.model_id == model_id)
                    )
                ).all()
                attributes = (
                    await db.execute(
                        select(UserDefinedAttribute).where(
                            UserDefinedAttribute.model_id == model_id
                        )
                    )
                ).scalars().all()
                dimensions = (
                    await db.execute(
                        select(Dimension).where(Dimension.model_id == model_id)
                    )
                ).scalars().all()
                measures = (
                    await db.execute(
                        select(Measure).where(Measure.model_id == model_id)
                    )
                ).scalars().all()
                columns = (
                    await db.execute(
                        select(ModelColumn).where(ModelColumn.model_table_id == table_id)
                    )
                ).scalars().all()
                return (
                    {name: {column for attr_name, column in rows if attr_name == name}
                     for name in ("A", "B", "C")},
                    {attribute.name: (attribute.validated, attribute.validation_error)
                     for attribute in attributes},
                    {dimension.name: (dimension.is_invalid, dimension.invalid_reason)
                     for dimension in dimensions},
                    {measure.name: (measure.is_invalid, measure.invalid_reason)
                     for measure in measures},
                    {column.column_name: column.drift_removed for column in columns},
                )

        # The API edit must atomically move A, B and C from x to y.
        response = await update_a("y")
        assert response.referenced_columns == ["y"]
        ref_map, attr_health, dim_health, measure_health, _ = await refs_and_health()
        assert ref_map == {"A": {"y"}, "B": {"y"}, "C": {"y"}}
        assert all(valid and error is None for valid, error in attr_health.values())
        assert dim_health["C dimension"] == (False, None)
        assert measure_health["C measure"] == (False, None)

        async def drift_after(source_ddl):
            async with factory() as db:
                db.info["tenant_id"] = current_user.tenant_id
                assert await db.scalar(text("SELECT current_schema()")) == schema
                if source_ddl:
                    await db.execute(text(source_ddl))
                    await db.commit()
                assert await db.scalar(text("SELECT current_schema()")) == schema
                assert await db.scalar(text("SELECT to_regclass('models')")) == "models"
                return await scheduler_drift.check_schema_drift(
                    model_id, db, tenant_id=current_user.tenant_id
                )

        def assert_source_probe_seen():
            qualified_name, connection, probed_model, probed_source, tenant_id = (
                source_probe_calls[-1]
            )
            assert qualified_name == f"{schema}.fact"
            assert connection.id == connection_id
            assert probed_model == model_id
            assert probed_source == source_id
            assert tenant_id == current_user.tenant_id

        # Removing the obsolete source input x must not invalidate the closure.
        old_column_drift = await drift_after(
            f'ALTER TABLE "{schema}"."fact" DROP COLUMN x'
        )
        assert_source_probe_seen()
        assert [(event.change_type, event.detail.get("column_name"))
                for event in old_column_drift.events] == [("column_removed", "x")]
        ref_map, attr_health, dim_health, measure_health, column_health = await refs_and_health()
        assert ref_map == {"A": {"y"}, "B": {"y"}, "C": {"y"}}
        assert all(valid and error is None for valid, error in attr_health.values())
        assert dim_health["C dimension"] == (False, None)
        assert measure_health["C measure"] == (False, None)
        assert column_health == {"id": False, "x": True, "y": False}

        # Removing the current input y must invalidate the complete UDA closure
        # and the dimension/measure that consume C through the model validator.
        new_column_drift = await drift_after(
            f'ALTER TABLE "{schema}"."fact" DROP COLUMN y'
        )
        assert_source_probe_seen()
        assert [(event.change_type, event.detail.get("column_name"))
                for event in new_column_drift.events] == [("column_removed", "y")]
        ref_map, attr_health, dim_health, measure_health, column_health = await refs_and_health()
        assert ref_map == {"A": {"y"}, "B": {"y"}, "C": {"y"}}
        assert all(not valid and "no longer exists" in (error or "")
                   for valid, error in attr_health.values())
        assert dim_health["C dimension"][0] is True
        assert measure_health["C measure"][0] is True
        assert column_health == {"id": False, "x": True, "y": True}

        # Restore x through the source, then repoint A through the real API.
        # The existing drift owner clears x's removal state; the API then
        # refreshes B/C refs and revalidates the bound fields under its lock.
        restored_old_column = await drift_after(
            f'ALTER TABLE "{schema}"."fact" ADD COLUMN x integer'
        )
        assert_source_probe_seen()
        assert [(event.change_type, event.detail.get("column_name"))
                for event in restored_old_column.events] == [("column_added", "x")]
        assert (await refs_and_health())[4] == {
            "id": False, "x": False, "y": True,
        }

        response = await update_a("x")
        assert response.referenced_columns == ["x"]
        ref_map, attr_health, dim_health, measure_health, _ = await refs_and_health()
        assert ref_map == {"A": {"x"}, "B": {"x"}, "C": {"x"}}
        assert all(valid and error is None for valid, error in attr_health.values())
        assert dim_health["C dimension"] == (False, None)
        assert measure_health["C measure"] == (False, None)


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_uda_edit_is_proved_on_the_source_for_its_dependents(monkeypatch):
    """An edit that breaks a valid dependent attribute on the source is refused;
    one the source accepts repairs an invalid dependent and the fields on it.
    A type change that a measure built on the attribute cannot aggregate is
    refused. A revalidation proved at the source marks the dependents it breaks
    invalid, with the fields built on them. Each edit is a draft change: the
    aggregate built for the deployed version keeps serving it, fresh and with
    no reason against it.

    The static check sees no operand types, so only the source can tell that
    ``UPPER(L)`` fails once ``L`` is an integer. Bug-16821, Bug-17331, Bug-17340.
    """
    from datetime import datetime, timezone

    from fastapi import HTTPException
    from shared.db.model_lock import acquire_model_definition_lock as real_lock
    from shared.db.models import AggregateColumn, AggregateDefinition, DataTarget, ModelVersion
    from shared.model_snapshot.serialiser import snapshot_model

    monkeypatch.setattr(uda_api, "acquire_model_definition_lock", real_lock)

    async def tenant_db(_tenant_id):
        async with factory() as session:
            yield session

    monkeypatch.setattr(uda_api, "get_tenant_db", tenant_db)

    async with _isolated_schema() as (factory, schema):
        project_id, model_id, table_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        connection_id, source_id = uuid.uuid4(), uuid.uuid4()
        x_id, label_id = uuid.uuid4(), uuid.uuid4()
        l_id, u_id, w_id, n_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        n_total_id, u_count_id, target_id, version_id, aggregate_id = (uuid.uuid4() for _ in range(5))
        tenant = f"uda-proof-{project_id.hex[:8]}"

        async with factory() as db:
            await db.execute(text(f'CREATE TABLE "{schema}"."fact" (x integer, label text)'))
            db.add(Project(id=project_id, slug=tenant, display_name="UDA source proof"))
            await db.flush()
            await real_lock(db, model_id)
            db.add(Model(
                id=model_id, project_id=project_id, slug=f"m-{model_id.hex[:8]}",
                display_name="UDA source proof", seed=uuid.uuid4().hex,
            ))
            await db.flush()
            db.add(ProjectConnection(
                id=connection_id, project_id=project_id, display_name="isolated PostgreSQL source",
                connection_type="postgresql", encrypted_credentials=_real_source_credentials(),
                config={"schema": schema},
            ))
            db.add(DataSource(
                id=source_id, model_id=model_id, project_connection_id=connection_id,
                source_type="postgresql", display_name="isolated source",
                default_schema=schema, config={},
            ))
            db.add(DataTarget(
                id=target_id, model_id=model_id, project_connection_id=connection_id,
                target_type="postgresql", display_name="isolated target", config={"schema": schema},
            ))
            await db.flush()
            db.add(ModelTable(
                id=table_id, model_id=model_id, source_id=source_id, table_type="fact",
                physical_name=f"{schema}.fact", alias="fact", display_name="Fact",
            ))
            await db.flush()
            db.add_all([
                ModelColumn(id=x_id, model_table_id=table_id, column_name="x",
                            data_type="integer", is_nullable=True),
                ModelColumn(id=label_id, model_table_id=table_id, column_name="label",
                            data_type="text", is_nullable=True),
                UserDefinedAttribute(id=l_id, model_id=model_id, table_id=table_id, name="L",
                                     expression="label", output_data_type="varchar", validated=True),
                UserDefinedAttribute(id=u_id, model_id=model_id, table_id=table_id, name="U",
                                     expression="UPPER(L)", output_data_type="varchar", validated=True),
                # Indirect dependent, saved invalid before this edit.
                UserDefinedAttribute(id=w_id, model_id=model_id, table_id=table_id, name="W",
                                     expression="LENGTH(U)", output_data_type="integer",
                                     validated=False, validation_error="earlier failure"),
                # Used by a measure only, by no other attribute.
                UserDefinedAttribute(id=n_id, model_id=model_id, table_id=table_id, name="N",
                                     expression="x", output_data_type="integer", validated=True),
            ])
            await db.flush()
            db.add_all([
                Dimension(id=uuid.uuid4(), model_id=model_id, name="W dimension",
                          user_defined_attribute_id=w_id, is_invalid=True,
                          invalid_reason="earlier failure"),
                Measure(id=uuid.uuid4(), model_id=model_id, name="W measure",
                        user_defined_attribute_id=w_id, data_type="integer", default_agg="sum",
                        is_invalid=True, invalid_reason="earlier failure"),
                Measure(id=n_total_id, model_id=model_id, name="N total",
                        user_defined_attribute_id=n_id, data_type="integer", default_agg="sum"),
                Measure(id=u_count_id, model_id=model_id, name="U count",
                        user_defined_attribute_id=u_id, data_type="bigint", default_agg="count"),
                *(UserDefinedAttributeColumnRef(attribute_id=attribute_id, column_id=label_id)
                  for attribute_id in (l_id, u_id, w_id)),
                UserDefinedAttributeColumnRef(attribute_id=n_id, column_id=x_id),
            ])
            await db.flush()
            # The model is deployed with N numeric, and a refreshed aggregate of
            # N total and U count serves that version.
            db.add(ModelVersion(
                id=version_id, model_id=model_id, version_number=1,
                snapshot_json=await snapshot_model(model_id, db), created_by="fixture",
            ))
            db.add(AggregateDefinition(
                id=aggregate_id, model_id=model_id, target_id=target_id,
                physical_table_name="n_total_aggregate", status="fresh", is_stale=False,
                last_refreshed_at=datetime.now(timezone.utc),
                built_for_version_id=version_id, built_for_epoch=1,
            ))
            await db.flush()
            db.add_all([
                AggregateColumn(
                    aggregate_definition_id=aggregate_id, measure_id=n_total_id,
                    physical_col_name="n_total_sum", stat_type="sum",
                ),
                AggregateColumn(
                    aggregate_definition_id=aggregate_id, measure_id=u_count_id,
                    physical_col_name="u_count", stat_type="count",
                ),
            ])
            model = await db.get(Model, model_id)
            model.target_id = target_id
            model.deployed_version_id, model.deploy_epoch = version_id, 1
            await db.commit()

        current_user = types.SimpleNamespace(tenant_id=tenant)
        _admit_test_tenant(monkeypatch, tenant)
        _discover_from_source_catalogue(monkeypatch)

        async def update(attr_id, **changes):
            return await uda_api.update_user_defined_attribute(
                project_id=project_id, model_id=model_id, table_id=table_id, attr_id=attr_id,
                body=UserDefinedAttributeUpdate(**changes), current_user=current_user,
            )

        async def health():
            async with factory() as db:
                attributes = (await db.execute(
                    select(UserDefinedAttribute).where(UserDefinedAttribute.model_id == model_id)
                )).scalars().all()
                fields = [
                    *(await db.execute(select(Dimension).where(Dimension.model_id == model_id))).scalars(),
                    *(await db.execute(select(Measure).where(Measure.model_id == model_id))).scalars(),
                ]
                return (
                    {a.name: (a.expression, a.validated, a.validation_error) for a in attributes},
                    {f.name: (f.is_invalid, f.invalid_reason) for f in fields},
                )

        before = await health()
        # L as an integer passes the static check of U and W, but the source
        # cannot run UPPER over an integer: the edit is refused, nothing changes.
        with pytest.raises(HTTPException) as refused:
            await update(l_id, expression="x", output_data_type="integer")
        assert refused.value.status_code == 422
        assert "U: " in refused.value.detail and "W: " not in refused.value.detail
        assert await health() == before

        # A revision the source accepts keeps U valid and repairs W, and the
        # fields made from W become valid again.
        await update(l_id, expression="LOWER(label)")
        attributes, fields = await health()
        assert attributes == {
            "L": ("LOWER(label)", True, None),
            "U": ("UPPER(L)", True, None),
            "W": ("LENGTH(U)", True, None),
            "N": ("x", True, None),
        }
        assert fields == {
            "W dimension": (False, None), "W measure": (False, None),
            "N total": (False, None), "U count": (False, None),
        }

        async def still_serving():
            async with factory() as db:
                aggregate = await db.get(AggregateDefinition, aggregate_id)
                model = await db.get(Model, model_id)
                return (
                    aggregate.status == "fresh" and aggregate.invalid_reason is None
                    and model.deployed_version_id == version_id
                )

        assert await still_serving()

        # A SUM cannot read text, so an attribute a SUM measure uses cannot
        # become text, whether only the declared type changes or the expression
        # changes with it; the measure keeps its verdict.
        for changes in ({"output_data_type": "varchar"},
                        {"expression": "label", "output_data_type": "varchar"}):
            settled = await health()
            with pytest.raises(HTTPException) as refused:
                await update(n_id, **changes)
            assert refused.value.status_code == 409
            assert "N total" in refused.value.detail
            assert await health() == settled
            assert await still_serving()

        # A revalidation proves L at the source together with its dependents and
        # records their verdicts: the dependents the new definition breaks are
        # marked invalid instead of refusing the save, and so are the fields
        # built on them. The aggregate of the deployed version keeps serving.
        await update(l_id, expression="x", output_data_type="integer", revalidate=True)
        attributes, fields = await health()
        assert attributes["L"] == ("x", True, None)
        assert attributes["U"][1] is False and attributes["U"][2]
        assert attributes["W"][1] is False
        assert fields["U count"][0] is True and fields["W measure"][0] is True
        assert fields["N total"] == (False, None)
        assert await still_serving()


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
@pytest.mark.parametrize("snapshot_version,legacy_caption", [(14, False), (15, False), (16, False), (15, True)])
async def test_named_calendar_aliases_and_caption_mapping_round_trip(tenant_schema_pool, snapshot_version, legacy_caption, monkeypatch):
    """Bug-12109: named calendars/direct aliases survive snapshot and project import.

    An older snapshot lacking the optional caption imports with it unset.
    """
    from shared.db.models import CalendarTable, HierarchyLevel, Join
    from shared.model_snapshot.project_serialiser import export_project
    from shared.model_snapshot.project_rehydrator import import_project
    from shared.model_snapshot.serialiser import snapshot_model
    from shared.db.model_lock import acquire_model_definition_lock
    from shared.schemas.pydantic_models import ModelTableCreate
    from shared.schemas.pydantic_models import HierarchyBatchDateRequest
    from src.api.tables import create_model_table
    from src.api.calendar import _create_calendar_alias
    from src.api import hierarchies as hierarchy_api
    from src.auth.middleware import CurrentUser
    from shared.model_snapshot import rehydrator, serialiser
    from unittest.mock import AsyncMock

    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as db:
            model_id = await _seed_model(db)
            (await db.get(Model, model_id)).slug = "calendar_model"
            project_id = (await db.get(Model, model_id)).project_id
            await acquire_model_definition_lock(db, model_id)
            connection = ProjectConnection(project_id=project_id, display_name="Calendar fixture", connection_type="postgresql", encrypted_credentials=encrypt_json({}), config={})
            db.add(connection)
            await db.flush()
            source = DataSource(model_id=model_id, project_connection_id=connection.id, source_type="postgresql", display_name="Calendar source")
            db.add(source)
            await db.flush()
            calendar = CalendarTable(data_source_id=source.id, table_name="reporting.custom_dates", dialect="postgresql", calendar_type="fiscal", date_column="business_day", year_column="fy", month_column="period", year_caption_column="chosen_caption", fiscal_year_start_month=4, autocreated=False)
            db.add(calendar)
            await db.flush()
            canonical = ModelTable(model_id=model_id, source_id=source.id, physical_name=calendar.table_name, alias="before_calendar", display_name="Before calendar", table_type="calendar", calendar_table_id=calendar.id)
            db.add(canonical)
            companion = ModelTable(id=uuid.UUID(int=1), model_id=model_id, source_id=source.id, physical_name=calendar.table_name, alias="existing_date_use", display_name="Existing date use", table_type="dim_detail", calendar_table_id=calendar.id)
            db.add(companion)
            await db.flush()
            db.add_all(ModelColumn(model_table_id=canonical.id, column_name=name, data_type=kind, is_nullable=False) for name, kind in (("business_day", "date"), ("fy", "integer"), ("period", "integer"), ("chosen_caption", "text")))
            await db.flush()
            renamed = await _create_calendar_alias(
                db, model_id=model_id, source_id=source.id, calendar=calendar, physical_names={calendar.table_name},
                alias="chosen_calendar", display_name="Chosen calendar",
            )
            assert renamed.id == canonical.id
            assert companion.alias == "existing_date_use"
            alias = await create_model_table(db, project_id=project_id, model_id=model_id, source_id=source.id, body=ModelTableCreate(physical_name=calendar.table_name, table_type="calendar", alias_of_table_id=canonical.id, alias="delivery_calendar", display_name="Delivery calendar"))
            events = ModelTable(model_id=model_id, source_id=source.id, physical_name="reporting.events", alias="events", display_name="Events", table_type="dim_detail")
            db.add(events)
            await db.flush()
            chosen_date = ModelColumn(model_table_id=events.id, column_name="event_date", data_type="date", is_nullable=False)
            delivery_date = ModelColumn(model_table_id=events.id, column_name="other_date", data_type="date", is_nullable=False)
            db.add_all([chosen_date, delivery_date])
            await db.flush()
            # The generated hierarchy uses event_date. The direct delivery alias
            # needs its own join to remain independently deployable.
            delivery_key = (await db.scalars(select(ModelColumn).where(
                ModelColumn.model_table_id == alias.id,
                ModelColumn.column_name == calendar.date_column,
            ))).one()
            db.add(Join(
                model_id=model_id, left_table_id=events.id, right_table_id=alias.id,
                left_column_id=delivery_date.id, right_column_id=delivery_key.id,
                join_type="left", cardinality="many_to_one",
            ))
            await db.commit()
            original_ids = {calendar.id, canonical.id, alias.id, source.id}

        async def tenant_db(_tenant):
            async with factory() as db:
                yield db

        monkeypatch.setattr(hierarchy_api, "get_tenant_db", tenant_db)
        # The router answers the fiscal key probe with no mismatch and the
        # calendar join key probe with no duplicate key.
        router_answers = {
            "fiscal_keys": ([], ["mismatch"], None),
            "calendar_join_key": ([], ["duplicate_key"], None),
        }

        async def router_batch(_model_id, queries, *_args, **_kwargs):
            return {label: router_answers[label] for label, _sql in queries}

        from src.api import calendar as calendar_api
        monkeypatch.setattr(hierarchy_api, "_introspect_batch_via_router", router_batch)
        monkeypatch.setattr(calendar_api, "_introspect_batch_via_router", router_batch)
        user = CurrentUser(user_id="calendar-fixture", tenant_id="calendar-fixture", email="calendar-fixture@example.test", role="tenant_admin", roles=["tenant_admin"])
        chosen = await hierarchy_api.batch_create_date_hierarchies(
            project_id, model_id,
            HierarchyBatchDateRequest(calendar_table_id=canonical.id, column_ids=[chosen_date.id]),
            current_user=user,
        )
        assert chosen.created_hierarchies == 1

        async with factory() as db:
            snapshot = await snapshot_model(model_id, db)
            assert snapshot["schema_version"] == 19
            # The existing gate must reject this format on an older v15
            # runtime before it reads or inserts any tenant row.
            older_reader_db = AsyncMock()
            with monkeypatch.context() as old_runtime:
                old_runtime.setattr(serialiser, "SNAPSHOT_SCHEMA_VERSION", 15)
                with pytest.raises(rehydrator.SnapshotVersionError, match="upgrade Tessallite first"):
                    await rehydrate_into_live(model_id, snapshot, older_reader_db)
            older_reader_db.get.assert_not_awaited()
            older_reader_db.execute.assert_not_awaited()
            assert snapshot["calendar_tables"][0]["year_caption_column"] == "chosen_caption"
            assert len(snapshot["hierarchies"]) == 1
            hierarchy = snapshot["hierarchies"][0]
            assert hierarchy["date_config"]["calendar_table_id"] == str(calendar.id)
            assert {key["id"] for key in hierarchy["date_config"]["generated_level_keys"]} == {
                level["id"] for level in hierarchy["levels"]
            }
            year = next(level for level in hierarchy["levels"] if level["time_unit"] == "year")
            caption_id = next(attribute["attribute_id"] for attribute in year["attributes"] if attribute["role"] == "display")
            assert next(column for column in snapshot["columns"] if column["id"] == caption_id)["column_name"] == "chosen_caption"
            if snapshot_version == 15:
                # F5: main v15 exports explicit column identities. The v16
                # importer/deployment validator must accept their equivalent
                # direct-table-alias form, without leaking an unknown ORM field.
                snapshot["schema_version"] = 15
                canonical_columns = {
                    row["column_name"]: row["id"] for row in snapshot["columns"]
                    if row["model_table_id"] == str(canonical.id)
                }
                for row in snapshot["columns"]:
                    if row["model_table_id"] == str(alias.id):
                        row["alias_of_column_id"] = canonical_columns[row["column_name"]]
                if legacy_caption:
                    # Bug-12744: earlier caption-v15 exports predate this ORM
                    # field entirely, including on canonical columns.
                    for row in snapshot["columns"]:
                        row.pop("alias_of_column_id", None)
                from src.api.versions import _validate_snapshot_for_deploy
                _validate_snapshot_for_deploy(snapshot, uuid.uuid4(), 1)
            await acquire_model_definition_lock(db, model_id)
            (await db.get(CalendarTable, calendar.id)).year_caption_column = "later_caption"
            await db.flush()
            await rehydrate_into_live(
                model_id, snapshot, db, preserve_aggregates=True,
                preserve_pockets=True, restore_governance=False,
                actor="calendar-fixture@example.test",
            )
            await db.commit()
            assert (await db.get(CalendarTable, calendar.id)).year_caption_column == "chosen_caption"
            bundle = await export_project(project_id, db, tenant_slug="calendar-fixture", sections={"connections"})
            for model_snapshot in bundle["models"]:
                model_snapshot["schema_version"] = snapshot_version
                if legacy_caption:
                    for column_snapshot in model_snapshot["columns"]:
                        column_snapshot.pop("alias_of_column_id", None)
                if snapshot_version < 16:
                    for hierarchy_snapshot in model_snapshot["hierarchies"]:
                        hierarchy_snapshot["date_config"].pop("generated_level_keys", None)
                if snapshot_version == 14:
                    for row in model_snapshot["calendar_tables"]:
                        row.pop("year_caption_column", None)
            db.info["tenant_id"] = user.tenant_id
            imported = await import_project(bundle, db, mode="create", project_slug_override="calendar-copy-" + uuid.uuid4().hex[:8], actor="calendar-fixture@example.test")
            await db.commit()

        async with factory() as db:
            target = (await db.execute(select(Model).where(Model.project_id == uuid.UUID(imported["project_id"])))).scalar_one()
            rows = (await db.execute(select(ModelTable).where(ModelTable.model_id == target.id))).scalars().all()
            by_alias = {table.alias: table for table in rows}
            restored = by_alias["chosen_calendar"]
            copied = by_alias["delivery_calendar"]
            assert restored.display_name == "Chosen calendar"
            assert copied.display_name == "Delivery calendar"
            assert copied.alias_of_table_id == restored.id
            assert copied.calendar_table_id == restored.calendar_table_id
            assert copied.source_id == restored.source_id
            assert copied.physical_name == restored.physical_name == "reporting.custom_dates"
            assert not ({copied.id, restored.id, restored.source_id, restored.calendar_table_id} & original_ids)
            registration = await db.get(CalendarTable, restored.calendar_table_id)
            assert registration.data_source_id == restored.source_id
            assert registration.year_caption_column == (None if snapshot_version == 14 else "chosen_caption")
            from shared.db.models import HierarchyDefinition
            imported_hierarchy = (await db.execute(select(HierarchyDefinition).where(HierarchyDefinition.model_id == target.id))).scalar_one()
            assert imported_hierarchy.date_config["calendar_table_id"] == str(registration.id)
            if snapshot_version == 16:
                imported_levels = (await db.execute(select(HierarchyLevel).where(
                    HierarchyLevel.hierarchy_id == imported_hierarchy.id,
                ))).scalars().all()
                assert imported_hierarchy.date_config["generated_level_keys"] == [
                    {"id": str(level.id), "key_attribute_id": str(level.key_attribute_id),
                     "key_attribute_source": level.key_attribute_source, "time_unit": level.time_unit}
                    for level in sorted(imported_levels, key=lambda level: level.ordinal)
                ]
            else:
                assert "generated_level_keys" not in imported_hierarchy.date_config
            copied_columns = (await db.execute(select(ModelColumn).where(ModelColumn.model_table_id == copied.id))).scalars().all()
            assert {column.column_name for column in copied_columns} == {"business_day", "fy", "period", "chosen_caption"}
            delivery_join = (await db.scalars(select(Join).where(
                Join.model_id == target.id, Join.left_table_id == by_alias["events"].id,
                Join.right_table_id == copied.id,
            ))).one()
            assert delivery_join.right_column_id == next(
                column.id for column in copied_columns if column.column_name == registration.date_column
            )
            delivery_date = await db.get(ModelColumn, delivery_join.left_column_id)
            assert delivery_date.model_table_id == by_alias["events"].id
            assert delivery_date.column_name == "other_date"
