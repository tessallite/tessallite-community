"""Alias source identity through real creation, snapshots, restore and migration.

Bug-11754. Uses only the integration suite's explicitly supplied scratch DB.
The API database provider is redirected; ORM, locks and persistence stay real.
"""
from __future__ import annotations

import copy
import uuid
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from shared.db.models import DataSource, FactGroup, FactGroupTableBinding, HierarchyDefinition, HierarchyLevel, HierarchyLevelAttribute, Join, Model, ModelColumn, ModelTable, ModelVersion, ProjectConnection
from shared.db.model_lock import acquire_model_definition_lock
from shared.model_snapshot.importer import prepare_snapshot_for_import
from shared.model_snapshot.rehydrator import rehydrate_into_live
from shared.model_snapshot.serialiser import snapshot_model
from shared.schemas.pydantic_models import JoinCreate, ModelTableCreate, ModelTableUpdate
from shared.security.credential_crypto import encrypt_json
from src.api.tables import create_table, update_table
from tests.integration.test_versioning_consistency_db import _DB_URL, _isolated_schema, _seed_model

pytestmark = [pytest.mark.integration, pytest.mark.asyncio, pytest.mark.skipif(not _DB_URL, reason="scratch PostgreSQL required")]
_USER = SimpleNamespace(
    tenant_id="alias-test", email="alias@example.test", role="tenant_admin", raw_token="alias-modeler",
)


@contextmanager
def _endpoint_db(factory):
    async def provider(_tenant):
        async with factory() as db:
            yield db
    with (
        patch("src.api.tables.get_tenant_db", provider),
        patch("src.api.table_attributes.get_tenant_db", provider),
    ):
        yield


async def _seed(factory):
    async with factory() as db:
        model_id = await _seed_model(db)
        project_id = (await db.get(Model, model_id)).project_id
        await acquire_model_definition_lock(db, model_id)
        connection = ProjectConnection(project_id=project_id, display_name="metadata fixture", connection_type="postgresql",
            encrypted_credentials=encrypt_json({"host":"unused.test", "port":5432, "database":"unused", "user":"fixture", "password":"fixture"}), config={})
        db.add(connection)
        await db.flush()
        source = DataSource(model_id=model_id, project_connection_id=connection.id,
                            source_type="postgresql", display_name="source", config={})
        db.add(source)
        await db.flush()
        table = ModelTable(model_id=model_id, source_id=source.id, table_type="fact",
                           physical_name="public.orders", alias="orders", display_name="Orders")
        db.add(table)
        await db.flush()
        db.add_all([ModelColumn(model_table_id=table.id, column_name=name, data_type=kind)
                    for name, kind in [("id", "INTEGER"), ("amount", "NUMERIC")]])
        await db.commit()
        return project_id, model_id, source.id, table.id


async def _alias(factory, ids, *, name="orders_shipments"):
    project_id, model_id, source_id, table_id = ids
    with _endpoint_db(factory):
        return await create_table(project_id, model_id, source_id,
            ModelTableCreate(alias_of_table_id=table_id, alias=name, table_type="fact",
                             physical_name="public.orders", display_name="Shipments"), _USER)


async def _join_alias(db, model_id, canonical_id, alias_id):
    key_by_table = {
        row.model_table_id: row.id for row in (await db.execute(select(ModelColumn).where(
            ModelColumn.model_table_id.in_((canonical_id, alias_id)),
            ModelColumn.column_name == "id",
        ))).scalars()
    }
    db.add(Join(
        model_id=model_id, left_table_id=canonical_id, right_table_id=alias_id,
        left_column_id=key_by_table[canonical_id], right_column_id=key_by_table[alias_id],
        join_type="left", cardinality="many_to_one",
    ))


@pytest.mark.parametrize(("existing_unlinked", "alias_first", "column_type"), [
    (False, False, "integer"),
    (False, True, "integer"),
    (True, False, "integer"),
    (True, True, "integer"),
    (True, True, "unknown"),
])
async def test_join_authored_alias_columns_save_and_deploy(
    existing_unlinked, alias_first, column_type, tenant_schema_pool,
):
    """Bug-11754, Bug-14178: save the alias keys and refuse an identical second join."""
    import asyncio
    from src.api import joins, versions

    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        ids = await _seed(factory)
        project_id, model_id, source_id, canonical_id = ids
        async with factory() as db:
            await acquire_model_definition_lock(db, model_id)
            db.add(ModelColumn(
                model_table_id=canonical_id, column_name="region_id",
                data_type=column_type, is_nullable=False,
            ))
            await db.commit()
        alias = await _alias(factory, ids)
        alias_ids = [alias.id]
        if column_type == "unknown":
            alias_ids.append((await _alias(factory, ids, name="orders_invoices")).id)
        existing_id = None
        async with factory() as db:
            await acquire_model_definition_lock(db, model_id)
            decoy_table = ModelTable(model_id=model_id, source_id=source_id, table_type="dim_detail",
                physical_name="public.other_orders", alias="other_orders", display_name="Other orders")
            db.add(decoy_table)
            await db.flush()
            decoy = ModelColumn(model_table_id=decoy_table.id, column_name="region_id", data_type="integer")
            db.add(decoy)
            if existing_unlinked:
                existing = (await db.execute(select(ModelColumn).where(
                    ModelColumn.model_table_id == alias.id, ModelColumn.column_name == "region_id",
                ))).scalar_one()
                existing.alias_of_column_id = None
                existing.data_type = "unknown"
                existing_id = existing.id
            for ordinal, table_id in enumerate([canonical_id, alias.id]):
                group = FactGroup(model_id=model_id, name=f"Group {ordinal}", slug=f"g{ordinal}")
                db.add(group)
                await db.flush()
                db.add(FactGroupTableBinding(fact_group_id=group.id, model_table_id=table_id))
            for sibling in alias_ids[1:]:
                await _join_alias(db, model_id, canonical_id, sibling)
            await db.commit()
            decoy_id = decoy.id

        async def provider(_tenant):
            async with factory() as db:
                yield db

        async def discover(path, payload, bearer):
            assert path == "discover-columns"
            assert payload["model_table_id"] == str(canonical_id)
            assert bearer == _USER.raw_token
            return [{"column_name": "region_id", "data_type": "integer", "is_nullable": True}]

        left, right = (alias.id, canonical_id) if alias_first else (canonical_id, alias.id)
        # Only DB providers and unrelated external collaborators are isolated.
        # Join resolution, Save's repeatable read, serialisation, deployment
        # alias validation, commits and deployed pointer/epoch are all real.
        with (
            patch.object(joins, "get_tenant_db", provider),
            patch("src.api.connections._connection_introspect_via_router", discover),
            patch.object(versions, "get_tenant_db", provider),
            patch("shared.model_snapshot.consistent_read.get_tenant_snapshot_session_factory", AsyncMock(return_value=factory)),
            patch.object(versions, "git_target", AsyncMock(return_value=None)),
            patch.object(versions, "_validate_join_population_on_deploy", AsyncMock(return_value=[])),
            patch.object(versions, "_validate_fact_group_paths_on_deploy", AsyncMock(return_value=([], []))),
            patch.object(versions, "_evict_query_router_cache", AsyncMock()),
            patch.object(versions, "emit_webhook", AsyncMock()),
            patch.object(versions, "trigger_predictive_cold_start", AsyncMock()),
            patch.object(versions, "_kick_aggregate_rebuild"),
            patch("shared.config.resolver.get_setting", AsyncMock(return_value=0)),
        ):
            body = JoinCreate(
                left_table_id=left, right_table_id=right,
                left_column_name="region_id", right_column_name="region_id",
            )
            first_join = await joins.create_join(project_id, model_id, body, _USER)
            with pytest.raises(HTTPException, match="already defined") as duplicate:
                await joins.create_join(project_id, model_id, body, _USER)
            assert duplicate.value.status_code == 422
            saved = await versions.create_version(project_id, model_id, versions.CreateVersionBody(), _USER)
            async with factory() as system_db:
                deployed = await versions.deploy_model(project_id, model_id,
                    versions.DeployBody(version_id=saved.id), _USER, system_db)
            if versions._background_tasks:
                await asyncio.gather(*list(versions._background_tasks))

        async with factory() as db:
            columns = (await db.execute(select(ModelColumn).where(
                ModelColumn.model_table_id.in_([canonical_id, *alias_ids]),
                ModelColumn.column_name == "region_id"))).scalars().all()
            assert len(columns) == 1 + len(alias_ids)
            assert all(c.data_type == column_type and c.is_nullable is False for c in columns)
            source = next(c for c in columns if c.model_table_id == canonical_id)
            copied = next(c for c in columns if c.model_table_id == alias.id)
            assert copied.alias_of_column_id == source.id != decoy_id
            assert source.alias_of_column_id is None
            if existing_unlinked:
                assert copied.id == existing_id
            saved_version = await db.get(ModelVersion, saved.id)
            assert saved_version.snapshot_json["schema_version"] == 19
            saved_join = next(
                join for join in saved_version.snapshot_json["joins"] if join["id"] == str(first_join.id)
            )
            assert saved_join["id"] == str(first_join.id)
            expected_keys = (copied.id, source.id) if alias_first else (source.id, copied.id)
            assert (saved_join["left_column_id"], saved_join["right_column_id"]) == tuple(map(str, expected_keys))
            saved_copy = next(c for c in saved_version.snapshot_json["columns"] if c["id"] == str(copied.id))
            assert saved_copy["alias_of_column_id"] == str(source.id)
            model = await db.get(Model, model_id)
            assert model.deployed_version_id == saved.id
            assert model.deploy_epoch == 1
            assert deployed["deployed_version_id"] == str(saved.id)


@pytest.mark.parametrize("old_snapshot", [False, True])
async def test_alias_creation_import_and_restore_keep_source_ids(old_snapshot, tenant_schema_pool):
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        ids = await _seed(factory)
        alias = await _alias(factory, ids)
        async with factory() as db:
            await acquire_model_definition_lock(db, ids[1])
            for ordinal, table_id in enumerate([ids[3], alias.id]):
                group = FactGroup(model_id=ids[1], name=f"Group {ordinal}", slug=f"g{ordinal}")
                db.add(group)
                await db.flush()
                db.add(FactGroupTableBinding(fact_group_id=group.id, model_table_id=table_id))
            await db.commit()
            snapshot = await snapshot_model(ids[1], db)
            canonical = {row["id"]: row for row in snapshot["columns"] if row["model_table_id"] == str(ids[3])}
            copies = [row for row in snapshot["columns"] if row["model_table_id"] == str(alias.id)]
            assert len(copies) == len(canonical) == 2
            assert {row["alias_of_column_id"] for row in copies} == set(canonical)
            assert all(canonical[row["alias_of_column_id"]]["column_name"] == row["column_name"] for row in copies)
            destination = uuid.uuid4()
            db.add(Model(id=destination, project_id=ids[0], slug="destination", display_name="Destination", seed=uuid.uuid4().hex))
            await db.commit()

        original = copy.deepcopy(snapshot)
        if old_snapshot:
            snapshot["schema_version"] = 14
            for row in snapshot["columns"]:
                row.pop("alias_of_column_id", None)
        connection_id = snapshot["data_sources"][0]["project_connection_id"]
        imported, missing = prepare_snapshot_for_import(snapshot, new_model_id=destination,
            connection_mapping={connection_id: connection_id})
        assert missing == []
        imported["model"]["slug"] = "destination"
        # An importer may emit aliases before their sources. Restore orders
        # the source links itself rather than relying on JSON row order.
        imported["columns"].sort(key=lambda row: row.get("alias_of_column_id") is None)
        async with factory() as db:
            await acquire_model_definition_lock(db, destination)
            await rehydrate_into_live(destination, imported, db)
            await db.commit()
        async with factory() as db:
            restored = await snapshot_model(destination, db)
            new_ids = {row["id"] for row in restored["columns"]}
            old_ids = {row["id"] for row in original["columns"]}
            assert len(new_ids) == 4 and new_ids.isdisjoint(old_ids)
            linked = [row for row in restored["columns"] if row.get("alias_of_column_id")]
            assert len(linked) == 2
            assert all(row["alias_of_column_id"] in new_ids for row in linked)
            # In-place restore keeps those identities on the second write.
            await acquire_model_definition_lock(db, destination)
            await rehydrate_into_live(destination, restored, db)
            await db.commit()
            again = await snapshot_model(destination, db)
            assert {r["id"]: r["alias_of_column_id"] for r in again["columns"]} == {
                r["id"]: r["alias_of_column_id"] for r in restored["columns"]}


async def test_explicit_alias_detach_and_relink_maintain_column_identity(tenant_schema_pool):
    """Bug-11802: the real hierarchy-attribute dependency query is awaited."""
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        ids = await _seed(factory)
        alias = await _alias(factory, ids)
        with _endpoint_db(factory):
            await update_table(*ids[:3], alias.id, ModelTableUpdate(alias_of_table_id=None), _USER)
        async with factory() as db:
            columns = (await db.execute(select(ModelColumn).where(ModelColumn.model_table_id == alias.id))).scalars().all()
            assert len(columns) == 2 and all(c.alias_of_column_id is None for c in columns)
        with _endpoint_db(factory):
            await update_table(*ids[:3], alias.id, ModelTableUpdate(alias_of_table_id=ids[3]), _USER)
        async with factory() as db:
            columns = (await db.execute(select(ModelColumn).where(ModelColumn.model_table_id == alias.id))).scalars().all()
            source_ids = set((await db.execute(select(ModelColumn.id).where(ModelColumn.model_table_id == ids[3]))).scalars())
            assert {c.alias_of_column_id for c in columns} == source_ids


async def test_alias_relink_keeps_the_hierarchy_attribute_dependency_guard(tenant_schema_pool):
    """Bug-11802: awaiting the check preserves its refusal for a used table."""
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        ids = await _seed(factory)
        alias = await _alias(factory, ids)
        with _endpoint_db(factory):
            await update_table(*ids[:3], alias.id, ModelTableUpdate(alias_of_table_id=None), _USER)
        async with factory() as db:
            await acquire_model_definition_lock(db, ids[1])
            key = (await db.execute(select(ModelColumn.id).where(ModelColumn.model_table_id == ids[3], ModelColumn.column_name == "id"))).scalar_one()
            attribute = (await db.execute(select(ModelColumn.id).where(ModelColumn.model_table_id == alias.id, ModelColumn.column_name == "amount"))).scalar_one()
            hierarchy = HierarchyDefinition(model_id=ids[1], name="Used", type="explicit")
            db.add(hierarchy)
            await db.flush()
            level = HierarchyLevel(hierarchy_id=hierarchy.id, name="Level", ordinal=0, key_attribute_id=key, key_attribute_source="physical_column")
            db.add(level)
            await db.flush()
            db.add(HierarchyLevelAttribute(level_id=level.id, attribute_id=attribute, attribute_source="physical_column", role="display"))
            await db.commit()
        with _endpoint_db(factory), pytest.raises(HTTPException) as refused:
            await update_table(*ids[:3], alias.id, ModelTableUpdate(alias_of_table_id=ids[3]), _USER)
        assert refused.value.status_code == 409
        assert "hierarchy levels" in str(refused.value.detail)


@pytest.mark.parametrize("writer", ["drift", "sync"])
@pytest.mark.parametrize("alias_first", [False, True])
async def test_discovery_links_new_alias_columns_before_snapshot_deploy(writer, alias_first, tenant_schema_pool):
    """Bug-11827 / Bug-13710 / Bug-13708: one discovery updates the family, and each alias needs its own join."""
    from shared.db.models import SchemaChangeEvent
    from shared.schema_drift.remediation import apply_remediation
    from src.api.table_attributes import ColumnSyncItem, sync_columns
    from src.api.versions import _validate_snapshot_for_deploy

    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        ids = await _seed(factory)
        project_id, model_id, source_id, canonical_id = ids
        alias = await _alias(factory, ids)
        sibling = await _alias(factory, ids, name="orders_returns")
        async with factory() as db:
            await acquire_model_definition_lock(db, model_id)
            # An identically named physical column elsewhere must never be
            # selected as the alias's source. The parent id qualifies it.
            unrelated = ModelTable(model_id=model_id, source_id=source_id,
                table_type="dim_detail", physical_name="public.other_orders",
                alias="other_orders", display_name="Other orders")
            db.add(unrelated)
            await db.flush()
            decoy = ModelColumn(model_table_id=unrelated.id, column_name="status", data_type="TEXT")
            db.add(decoy)
            for ordinal, table_id in enumerate([canonical_id, alias.id]):
                group = FactGroup(model_id=model_id, name=f"Group {ordinal}", slug=f"g{ordinal}")
                db.add(group)
                await db.flush()
                db.add(FactGroupTableBinding(fact_group_id=group.id, model_table_id=table_id))
            await _join_alias(db, model_id, canonical_id, alias.id)
            await db.flush()
            incomplete = await snapshot_model(model_id, db)
            with pytest.raises(HTTPException, match="orders_returns.*has no join") as refused:
                _validate_snapshot_for_deploy(incomplete, uuid.uuid4(), 1)
            assert refused.value.status_code == 409
            await _join_alias(db, model_id, canonical_id, sibling.id)
            await db.commit()
            decoy_id = decoy.id

        discovered_on = alias.id if alias_first else canonical_id
        # A second pass must preserve both ids, without duplicate inserts.
        first_ids = None
        for _pass in range(2):
            if writer == "sync":
                with _endpoint_db(factory):
                    await sync_columns(project_id, model_id, discovered_on,
                        [ColumnSyncItem(column_name="status", data_type="TEXT",
                                        is_nullable=False, is_primary_key=False)], _USER)
            else:
                async with factory() as db:
                    await acquire_model_definition_lock(db, model_id)
                    event = SchemaChangeEvent(id=uuid.uuid4(), model_id=model_id,
                        source_id=source_id, table_name="public.orders", change_type="column_added",
                        detail={"model_table_id": str(discovered_on), "column_name": "status", "data_type": "TEXT"},
                        is_breaking=False)
                    db.add(event)
                    await apply_remediation(model_id, [event], db)
                    await db.commit()

            async with factory() as db:
                columns = (await db.execute(select(ModelColumn).where(
                    ModelColumn.model_table_id.in_([canonical_id, alias.id, sibling.id]),
                    ModelColumn.column_name == "status"))).scalars().all()
                assert len(columns) == 3
                source = next(c for c in columns if c.model_table_id == canonical_id)
                copies = [column for column in columns if column.model_table_id != canonical_id]
                assert {copy.alias_of_column_id for copy in copies} == {source.id}
                assert source.id != decoy_id and source.alias_of_column_id is None
                assert all(column.data_type == "TEXT" for column in columns)
                assert all(column.is_hidden is (writer == "drift") for column in columns)
                if writer == "sync":
                    assert all(not column.is_nullable and not column.is_primary_key for column in columns)
                persisted_ids = {column.id for column in columns}
                if first_ids is None:
                    first_ids = persisted_ids
                assert persisted_ids == first_ids
                snapshot = await snapshot_model(model_id, db)
                # Exercise the deployment gate that rejected discovered aliases,
                # including its unchanged strict source-id validator.
                _validate_snapshot_for_deploy(snapshot, uuid.uuid4(), 1)


@pytest.mark.parametrize("reference_kind", ["foreign_model", "same_model", "self"])
@pytest.mark.parametrize("column_has_id", [True, False])
async def test_import_rejects_alias_references_on_canonical_columns_before_replacing_rows(
    reference_kind, column_has_id, tenant_schema_pool,
):
    """Bug-11954: canonical columns cannot inherit cross-model cascade edges.

    Referenced rows really exist, so the FK alone accepts them. Removing a
    column id must not bypass validation. Refusal keeps the destination rows.
    """
    from shared.model_snapshot.rehydrator import SnapshotSchemaError

    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        source, destination, foreign = [await _seed(factory) for _ in range(3)]
        async with factory() as db:
            await acquire_model_definition_lock(db, source[1])
            group = FactGroup(model_id=source[1], name="Orders", slug="orders")
            db.add(group)
            await db.flush()
            db.add(FactGroupTableBinding(fact_group_id=group.id, model_table_id=source[3]))
            await db.commit()
            snapshot = await snapshot_model(source[1], db)
            canonical = next(row for row in snapshot["columns"] if row["column_name"] == "amount")
            sibling = next(row for row in snapshot["columns"] if row["column_name"] == "id")
            foreign_column = (await db.execute(select(ModelColumn.id).where(
                ModelColumn.model_table_id == foreign[3], ModelColumn.column_name == "id"))).scalar_one()
            canonical["alias_of_column_id"] = {
                "foreign_model": str(foreign_column), "same_model": sibling["id"], "self": canonical["id"],
            }[reference_kind]
            if not column_has_id:
                canonical.pop("id")
            destination_columns = set((await db.execute(select(ModelColumn.id).where(
                ModelColumn.model_table_id == destination[3]))).scalars())
            source_connection = snapshot["data_sources"][0]["project_connection_id"]
            destination_connection = (await db.get(DataSource, destination[2])).project_connection_id
        imported, missing = prepare_snapshot_for_import(snapshot, new_model_id=destination[1],
            connection_mapping={source_connection: str(destination_connection)})
        assert missing == []
        async with factory() as db:
            await acquire_model_definition_lock(db, destination[1])
            with pytest.raises(SnapshotSchemaError, match="canonical|stable ids"):
                await rehydrate_into_live(destination[1], imported, db)
            assert set((await db.execute(select(ModelColumn.id).where(
                ModelColumn.model_table_id == destination[3]))).scalars()) == destination_columns
            assert await db.get(ModelColumn, foreign_column) is not None
