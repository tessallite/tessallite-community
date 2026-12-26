"""Model snapshot restore, export and identity checks against PostgreSQL."""
from copy import deepcopy
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from shared.db.model_write_lock_guard import model_write_lock_exempt
from shared.db.models import (
    DataTarget, Dimension, FactGroup, FactGroupTableBinding, GlossaryEntry,
    HierarchyDefinition, HierarchyLevel, HierarchyLevelAttribute, Model, ModelVersion,
    SourceColumnStatistics, SourceStatistics, UserDefinedAttribute,
    UserDefinedAttributeColumnRef,
)
from shared.model_snapshot.project_serialiser import export_project
from shared.model_snapshot.serialiser import snapshot_model
from shared.model_snapshot.slug_utils import insert_model_with_slug_retry
from src.api import versions
from src.auth.middleware import CurrentUser
from tests.integration.test_table_classification_db import _seed
from tests.integration.test_versioning_consistency_db import _DB_URL, _isolated_schema, _seed_model

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["revert", "discard"])
@pytest.mark.parametrize("missing", [None, "source", "target", "llm"])
async def test_restore_keeps_model_address_and_reports_unavailable_dependencies(
    tenant_schema_pool, monkeypatch, operation, missing,
):
    """Restore the saved definition at the current address or leave the draft intact."""
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _):
        async with factory() as db:
            async with model_write_lock_exempt(db, "test: seed the model before declaring its fact group"):
                project_id, model_id, _, table_id, columns, *_ = await _seed(db)
            await versions.acquire_model_definition_lock(db, model_id)
            model = await db.get(Model, model_id)
            model.slug = "orders_current"
            model.display_name = "Current draft"
            group = FactGroup(model_id=model_id, name="Orders", slug="orders")
            date_key = UserDefinedAttribute(
                model_id=model_id, table_id=table_id, name="Order day",
                expression="business_date", output_data_type="date", validated=True,
            )
            hierarchy = HierarchyDefinition(model_id=model_id, name="Order date", type="date_embedded")
            db.add_all([group, date_key, hierarchy])
            await db.flush()
            level = HierarchyLevel(
                hierarchy_id=hierarchy.id, name="Day", ordinal=0, time_unit="day",
                key_attribute_id=date_key.id, key_attribute_source="user_defined_attribute",
            )
            db.add_all([
                FactGroupTableBinding(fact_group_id=group.id, model_table_id=table_id),
                UserDefinedAttributeColumnRef(attribute_id=date_key.id, column_id=columns[2]),
                level,
            ])
            await db.flush()
            level_id = level.id
            date_key_id = date_key.id
            draft = await snapshot_model(model_id, db)
            snapshot = deepcopy(draft)
            snapshot["model"].update(slug="orders_previous", display_name="Saved definition")
            snapshot["attribute_relationships"] = [{"id": str(uuid4())}]
            missing_id = str(uuid4())
            if missing == "source":
                snapshot["data_sources"][0]["project_connection_id"] = missing_id
            elif missing == "target":
                snapshot["data_targets"] = [{
                    "id": str(uuid4()), "model_id": str(model_id), "target_type": "postgresql",
                    "display_name": "Historical target", "project_connection_id": missing_id, "config": {},
                }]
            elif missing == "llm":
                snapshot["model"]["llm_config_id"] = missing_id
            version = ModelVersion(
                model_id=model_id, version_number=1, created_by="fixture", snapshot_json=snapshot,
            )
            db.add(version)
            await db.flush()
            version_id = version.id
            await db.commit()

        async def tenant_db(tenant_id):
            async with factory() as db:
                db.info["tenant_id"] = tenant_id
                yield db

        monkeypatch.setattr(versions, "get_tenant_db", tenant_db)
        monkeypatch.setattr(versions, "_refresh_agent_context", AsyncMock())
        monkeypatch.setattr(versions, "_evict_query_router_cache", AsyncMock())
        monkeypatch.setattr(versions, "emit_webhook", AsyncMock())
        monkeypatch.setattr(versions, "git_target", AsyncMock(return_value=None))
        user = CurrentUser(
            user_id="fixture", tenant_id="fixture", email="admin@example.test",
            role="tenant_admin", roles=["tenant_admin"],
        )

        async def restore(system_db):
            if operation == "discard":
                return (await versions.discard_draft(
                    project_id, model_id, versions.DiscardDraftBody(), current_user=user,
                )).model_dump()
            return await versions.revert_to_version(
                project_id, model_id, version_id, versions.RevertBody(confirm=str(version_id)),
                current_user=user, system_db=system_db,
            )

        async for system_db in versions.get_system_db():
            if missing is None:
                result = await restore(system_db)
                assert result["status"] == "ok"
                assert any("retired attribute relationships" in note for note in result["restore_warnings"])
            else:
                with pytest.raises(HTTPException) as refusal:
                    await restore(system_db)
                assert refusal.value.status_code == 409
                assert missing_id in refusal.value.detail
                assert {
                    "source": "Source", "target": "Historical target", "llm": "LLM configuration",
                }[missing] in refusal.value.detail

        async with factory() as check:
            if missing is not None:
                after = await snapshot_model(model_id, check)
                after.pop("exported_at")
                draft.pop("exported_at")
                assert after == draft
            stored = await check.get(Model, model_id)
            assert stored.slug == "orders_current"
            assert stored.display_name == ("Saved definition" if missing is None else "Current draft")
            assert stored.deployed_version_id is None
            level = await check.get(HierarchyLevel, level_id)
            assert level is not None and level.key_attribute_id == date_key_id
            assert not (await check.scalars(select(Dimension).where(Dimension.model_id == model_id))).all()
            assert not (await check.scalars(select(DataTarget).where(DataTarget.model_id == model_id))).all()
            history = (await check.scalars(
                select(ModelVersion).where(ModelVersion.model_id == model_id).order_by(ModelVersion.version_number)
            )).all()
            assert history[0].snapshot_json["model"]["slug"] == "orders_previous"
            if operation == "revert" and missing is None:
                assert [row.version_number for row in history] == [1, 2]
                assert history[1].snapshot_json["model"]["slug"] == "orders_current"
            else:
                assert [row.version_number for row in history] == [1]


@pytest.mark.asyncio
async def test_snapshots_exclude_source_samples_and_serialize_level_attributes_in_identity_order(
    tenant_schema_pool,
):
    """Bug-13742 and Bug-14218."""
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _):
        async with factory() as db:
            project_id, model_id, source_id, table_id, columns, *_ = await _seed(db)
            await versions.acquire_model_definition_lock(db, model_id)
            stats = SourceStatistics(data_source_id=source_id, model_table_id=table_id, row_count=42)
            hierarchy = HierarchyDefinition(model_id=model_id, name="Calendar", type="explicit")
            db.add_all([stats, hierarchy])
            await db.flush()
            level = HierarchyLevel(
                hierarchy_id=hierarchy.id, name="Date", ordinal=0,
                key_attribute_id=columns[2], key_attribute_source="physical_column",
            )
            db.add(level)
            await db.flush()
            low, high = sorted([uuid4(), uuid4()])
            db.add_all([
                HierarchyLevelAttribute(id=high, level_id=level.id, attribute_id=columns[0],
                                        attribute_source="physical_column", role="display"),
                HierarchyLevelAttribute(id=low, level_id=level.id, attribute_id=columns[1],
                                        attribute_source="physical_column", role="display"),
                GlossaryEntry(model_id=model_id, term="Customer", definition="An account",
                              source="user", sample_values=["source-sample"]),
                SourceColumnStatistics(
                    source_statistics_id=stats.id, model_column_id=columns[0], distinct_count=8,
                    min_value="source-min", max_value="source-max", top_values=[["source-top", 2]],
                ),
            ])
            await db.flush()
            saved = await snapshot_model(model_id, db)
            old = deepcopy(saved)
            old["source_statistics"][0]["columns"][0].update(
                min_value="source-min", max_value="source-max", top_values=[["source-top", 2]],
            )
            old["glossary_entries"][0]["sample_values"] = ["source-sample"]
            db.add(ModelVersion(model_id=model_id, version_number=1, created_by="fixture", snapshot_json=old))
            await db.flush()
            bundle = await export_project(project_id, db, tenant_slug="fixture", sections=set())

        model_export, = bundle["models"]
        exported_history = model_export["model_versions"][0]["snapshot_json"]
        for snapshot in (saved, model_export, exported_history):
            assert snapshot["source_statistics"][0]["row_count"] == 42
            column = snapshot["source_statistics"][0]["columns"][0]
            assert column["distinct_count"] == 8
            assert {"min_value", "max_value", "top_values"}.isdisjoint(column)
            glossary = snapshot["glossary_entries"][0]
            assert glossary["definition"] == "An account"
            assert "sample_values" not in glossary
            attributes = snapshot["hierarchies"][0]["levels"][0]["attributes"]
            assert [UUID(attribute["id"]) for attribute in attributes] == [low, high]


@pytest.mark.asyncio
async def test_import_slug_retry_distinguishes_project_slug_collision_from_duplicate_model_id(tenant_schema_pool):
    """Bug-14768."""
    async with _isolated_schema(pool=tenant_schema_pool, tables=("models",)) as (factory, _):
        async with factory() as db:
            existing_id = await _seed_model(db)
            existing = await db.get(Model, existing_id)
            existing.slug = "sales_2024"
            await db.commit()
            project_id = existing.project_id

            # Simulate a stale pre-insert slug read against the actual unique constraint.
            copied, slug = await insert_model_with_slug_retry(
                db, project_id=project_id, base_slug="sales_2024",
                existing_slugs=set(), display_name="Copy",
            )
            await db.commit()
            assert copied.slug == slug == "sales_2024_2"

            cap_guard = AsyncMock()
            with pytest.raises(IntegrityError):
                await insert_model_with_slug_retry(
                    db, project_id=project_id, base_slug="alternate",
                    existing_slugs=set(), display_name="Conflicting ID",
                    new_model_id=existing_id, cap_guard=cap_guard,
                )
            cap_guard.assert_awaited_once()
            await db.commit()
            assert set((await db.scalars(select(Model.slug))).all()) == {"sales_2024", "sales_2024_2"}
