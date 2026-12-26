"""FactGroup and explicit ModelTable alias snapshot contracts."""
from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import pytest

from shared.db.models import FactGroup, FactGroupTableBinding, ModelTable
from shared.model_snapshot.importer import prepare_snapshot_for_import
from shared.model_snapshot.rehydrator import SnapshotSchemaError, _insert_fact_groups
from shared.model_snapshot.serialiser import _row_to_dict
from shared.model_snapshot.snapshot_owned_tables import (
    reset_cache as reset_snapshot_owned_tables_cache,
    snapshot_owned_tables,
)


def _capture_db():
    db = AsyncMock()
    captured: list[dict] = []
    statements = []

    async def _execute(statement):
        statements.append(statement)
        captured.append(dict(statement.compile().params))
        return MagicMock()

    db.execute = AsyncMock(side_effect=_execute)
    db._captured = captured
    db._statements = statements
    return db


def _snapshot(*, group_id=None, table_id=None):
    group_id = group_id or uuid.uuid4()
    table_id = table_id or uuid.uuid4()
    binding_id = uuid.uuid4()
    model_id = uuid.uuid4()
    group = {
        "id": str(group_id),
        "model_id": str(model_id),
        "name": "Orders",
        "slug": "orders",
        "table_bindings": [
            {
                "id": str(binding_id),
                "fact_group_id": str(group_id),
                "model_table_id": str(table_id),
            }
        ],
    }
    return {
        "tables": [{"id": str(table_id)}],
        "fact_groups": [group],
    }, group_id, table_id, binding_id, model_id


def test_fact_group_and_alias_rows_are_serialisable_without_retracted_fields():
    group_id = uuid.uuid4()
    table_id = uuid.uuid4()
    canonical = ModelTable(
        id=table_id,
        model_id=uuid.uuid4(),
        source_id=uuid.uuid4(),
        table_type="fact",
        physical_name="public.orders",
        alias="orders",
        display_name="Orders",
    )
    alias = ModelTable(
        id=uuid.uuid4(),
        model_id=canonical.model_id,
        source_id=canonical.source_id,
        alias_of_table_id=canonical.id,
        table_type="fact",
        physical_name=canonical.physical_name,
        alias="forecast_orders",
        display_name="Forecast orders",
    )
    group = FactGroup(
        id=group_id,
        model_id=canonical.model_id,
        name="Orders",
        slug="orders",
    )
    binding = FactGroupTableBinding(
        id=uuid.uuid4(),
        fact_group_id=group_id,
        model_table_id=table_id,
    )

    row = _row_to_dict(group, exclude=("created_at", "updated_at"))
    binding_row = _row_to_dict(binding, exclude=("created_at", "updated_at"))
    alias_row = _row_to_dict(alias, exclude=("created_at", "updated_at"))

    assert row == {
        "id": str(group_id),
        "model_id": str(canonical.model_id),
        "name": "Orders",
        "slug": "orders",
    }
    assert binding_row["fact_group_id"] == str(group_id)
    assert binding_row["model_table_id"] == str(table_id)
    assert alias_row["alias_of_table_id"] == str(canonical.id)
    assert not {
        "anchor_table_id", "native_grain_json", "status", "measure_ids"
    } & row.keys()
    assert not {
        "role", "population_role", "join_path_hash"
    } & binding_row.keys()


def test_fact_group_rows_are_revert_owned():
    reset_snapshot_owned_tables_cache()
    owned = snapshot_owned_tables()
    assert "fact_groups" in owned
    assert "fact_group_table_bindings" in owned


@pytest.mark.asyncio
async def test_insert_fact_groups_rescopes_group_and_restores_membership():
    snap, group_id, table_id, binding_id, _ = _snapshot()
    target_model_id = uuid.uuid4()
    db = _capture_db()

    await _insert_fact_groups(target_model_id, snap, db)

    assert db._captured[0]["id"] == group_id
    assert db._captured[0]["model_id"] == target_model_id
    assert db._captured[1]["id"] == binding_id
    assert db._captured[1]["fact_group_id"] == group_id
    assert db._captured[1]["model_table_id"] == table_id


@pytest.mark.asyncio
async def test_insert_fact_groups_rejects_binding_outside_snapshot():
    snap, _, _, _, _ = _snapshot()
    snap["fact_groups"][0]["table_bindings"][0]["model_table_id"] = str(uuid.uuid4())
    db = _capture_db()

    with pytest.raises(SnapshotSchemaError, match="outside the snapshot"):
        await _insert_fact_groups(uuid.uuid4(), snap, db)

    # The declaration row may be staged before nested bindings are checked;
    # the caller transaction rolls it back with the typed error.
    assert len(db._captured) == 1


@pytest.mark.asyncio
async def test_insert_fact_groups_rejects_duplicate_binding_ids():
    snap, group_id, table_id, binding_id, model_id = _snapshot()
    duplicate_group_id = uuid.uuid4()
    snap["fact_groups"].append(
        {
            "id": str(duplicate_group_id),
            "model_id": str(model_id),
            "name": "Other",
            "slug": "other",
            "table_bindings": [
                {
                    "id": str(binding_id),
                    "fact_group_id": str(duplicate_group_id),
                    "model_table_id": str(table_id),
                }
            ],
        }
    )
    db = _capture_db()

    with pytest.raises(SnapshotSchemaError, match="unique stable id"):
        await _insert_fact_groups(model_id, snap, db)


def test_import_rekeys_fact_group_and_alias_relationship():
    snapshot, group_id, table_id, binding_id, model_id = _snapshot()
    snapshot["model"] = {"id": str(model_id)}
    snapshot["tables"][0].update(
        {
            "model_id": str(model_id),
            "source_id": str(uuid.uuid4()),
            "table_type": "fact",
            "physical_name": "public.orders",
        }
    )
    alias_id = str(uuid.uuid4())
    snapshot["tables"].append(
        {
            "id": alias_id,
            "model_id": str(model_id),
            "source_id": snapshot["tables"][0]["source_id"],
            "alias_of_table_id": str(table_id),
            "table_type": "fact",
            "physical_name": "public.orders",
        }
    )
    snapshot["aggregates"] = [{"id": str(uuid.uuid4()), "model_id": str(model_id),
                               "fact_group_id": str(group_id), "grain": []}]
    snapshot["pockets"] = [{"id": str(uuid.uuid4()), "model_id": str(model_id),
                            "fact_group_id": str(group_id), "defining_sql": "SELECT * FROM orders"}]
    new_model_id = uuid.uuid4()

    imported, missing_connections = prepare_snapshot_for_import(
        snapshot,
        new_model_id=new_model_id,
    )

    group = imported["fact_groups"][0]
    binding = group["table_bindings"][0]
    assert missing_connections == []
    assert UUID(group["id"]) != group_id
    assert UUID(binding["id"]) != binding_id
    assert group["model_id"] == imported["model"]["id"] == str(new_model_id)
    assert imported["aggregates"][0]["fact_group_id"] == group["id"]
    # Bug-13031: portable pockets use the same remapped group identity.
    assert imported["pockets"][0]["fact_group_id"] == group["id"]
    assert binding["fact_group_id"] == group["id"]
    assert binding["model_table_id"] == imported["tables"][0]["id"]
    imported_alias = next(
        row
        for row in imported["tables"]
        if row.get("alias_of_table_id") == imported["tables"][0]["id"]
    )
    assert imported_alias["alias_of_table_id"] == imported["tables"][0]["id"]
    assert imported_alias["id"] != alias_id
    assert imported["tables"][0]["id"] != str(table_id)


def test_fact_group_rows_do_not_reintroduce_removed_families():
    from shared.db.models import FactGroupDimensionBinding, Measure

    assert not hasattr(FactGroup, "anchor_table_id")
    assert not hasattr(FactGroup, "native_grain_json")
    assert not hasattr(FactGroupTableBinding, "role")
    assert not hasattr(FactGroupTableBinding, "population_role")
    assert not hasattr(FactGroupTableBinding, "join_path_hash")
    assert not hasattr(FactGroupDimensionBinding, "key_column_id")
    assert not hasattr(FactGroupDimensionBinding, "grain_rank")
    assert not hasattr(FactGroupDimensionBinding, "grain_descriptor")
    assert not hasattr(FactGroupDimensionBinding, "compatibility")
    assert not hasattr(Measure, "fact_group_id")


@pytest.mark.parametrize("reference", ["not-a-uuid", str(uuid.uuid4())], ids=["not-a-uuid", "unknown-group"])
def test_pocket_import_refuses_a_group_outside_its_model(reference):
    """Bug-13031: a portable soft reference is still model scoped."""
    from shared.model_snapshot.rehydrator import validate_pocket_import_fields
    snapshot, *_ = _snapshot()
    snapshot["pockets"] = [{"fact_group_id": reference}]
    with pytest.raises(SnapshotSchemaError, match="fact_group_id"):
        validate_pocket_import_fields(snapshot)
