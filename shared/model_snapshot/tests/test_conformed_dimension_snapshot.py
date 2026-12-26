"""Conformed-dimension declaration validation and immutable import wiring."""
from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

from shared.db.models import ConformedDimension, FactGroupDimensionBinding
from shared.model_snapshot.importer import prepare_snapshot_for_import
from shared.model_snapshot.rehydrator import (
    SnapshotSchemaError,
    _insert_conformed_dimension_bindings,
)
from shared.model_snapshot.snapshot_owned_tables import (
    reset_cache as reset_snapshot_owned_tables_cache,
    snapshot_owned_tables,
)


class _FakeDB:
    def __init__(self, project_id):
        self.project_id = project_id
        self.added = []
        self.executed = []
        self.flushed = False

    async def execute(self, statement):
        self.executed.append(statement)
        compiled = str(statement.compile())
        if "models.project_id" in compiled:
            return SimpleNamespace(scalar_one_or_none=lambda: self.project_id)
        return SimpleNamespace(scalar_one_or_none=lambda: None)

    def add(self, row):
        self.added.append(row)

    async def flush(self):
        self.flushed = True


def _snapshot(*, binding_model_id=None):
    model_id = uuid.uuid4()
    project_id = uuid.uuid4()
    table_id = uuid.uuid4()
    column_id = uuid.uuid4()
    group_id = uuid.uuid4()
    dimension_id = uuid.uuid4()
    identity_id = uuid.uuid4()
    binding_id = uuid.uuid4()
    return {
        "model": {"id": str(model_id), "project_id": str(project_id)},
        "tables": [{"id": str(table_id)}],
        "columns": [{"id": str(column_id), "model_table_id": str(table_id)}],
        "dimensions": [{
            "id": str(dimension_id),
            "source_column_id": str(column_id),
        }],
        "fact_groups": [{
            "id": str(group_id),
            "table_bindings": [{"model_table_id": str(table_id)}],
        }],
        "conformed_dimensions": [{
            "id": str(identity_id),
            "project_id": str(project_id),
            "name": "Customer",
            "display_name": "Customer",
            "bindings": [{
                "id": str(binding_id),
                "model_id": str(binding_model_id or model_id),
                "fact_group_id": str(group_id),
                "dimension_id": str(dimension_id),
                "conformed_dimension_id": str(identity_id),
            }],
        }],
    }, model_id, project_id


@pytest.mark.asyncio
async def test_conformed_binding_rehydrates_identity_and_explicit_relationships():
    snapshot, model_id, project_id = _snapshot()
    db = _FakeDB(project_id)

    await _insert_conformed_dimension_bindings(model_id, snapshot, db)

    identity = next(row for row in db.added if isinstance(row, ConformedDimension))
    binding = next(
        row for row in db.added if isinstance(row, FactGroupDimensionBinding)
    )
    assert identity.project_id == project_id
    assert identity.name == "Customer"
    assert binding.model_id == model_id
    assert binding.fact_group_id == uuid.UUID(
        snapshot["conformed_dimensions"][0]["bindings"][0]["fact_group_id"]
    )
    assert binding.dimension_id == uuid.UUID(
        snapshot["conformed_dimensions"][0]["bindings"][0]["dimension_id"]
    )
    assert not hasattr(binding, "key_column_id")
    assert not hasattr(binding, "grain_rank")
    assert not hasattr(binding, "compatibility")
    assert db.flushed


@pytest.mark.asyncio
async def test_conformed_binding_refuses_foreign_model():
    snapshot, model_id, project_id = _snapshot(binding_model_id=uuid.uuid4())
    with pytest.raises(SnapshotSchemaError, match="unknown or foreign"):
        await _insert_conformed_dimension_bindings(
            model_id, snapshot, _FakeDB(project_id)
        )


@pytest.mark.asyncio
async def test_bug10481_same_name_identity_is_a_schema_error_not_a_raw_violation():
    snapshot, model_id, project_id = _snapshot()
    other_identity = uuid.uuid4()

    class _NameTakenDB(_FakeDB):
        async def execute(self, statement):
            compiled = str(statement.compile())
            if "conformed_dimensions.name = " in compiled:
                self.executed.append(statement)
                return SimpleNamespace(scalar_one_or_none=lambda: other_identity)
            return await super().execute(statement)

    db = _NameTakenDB(project_id)
    with pytest.raises(SnapshotSchemaError, match="already used"):
        await _insert_conformed_dimension_bindings(model_id, snapshot, db)
    assert not any(isinstance(row, ConformedDimension) for row in db.added)


def test_conformed_binding_ids_are_rekeyed_together():
    snapshot, _, _ = _snapshot()
    imported, missing = prepare_snapshot_for_import(
        snapshot, new_model_id=uuid.uuid4()
    )
    assert missing == []
    assert imported["conformed_dimensions"][0]["id"] != snapshot["conformed_dimensions"][0]["id"]
    assert imported["conformed_dimensions"][0]["bindings"][0]["id"] != snapshot["conformed_dimensions"][0]["bindings"][0]["id"]
    assert imported["conformed_dimensions"][0]["bindings"][0]["conformed_dimension_id"] == imported["conformed_dimensions"][0]["id"]


def test_conformed_binding_is_snapshot_owned():
    reset_snapshot_owned_tables_cache()
    assert "fact_group_dimension_bindings" in snapshot_owned_tables()


def test_conformed_rows_do_not_reintroduce_duplicate_semantic_fields():
    identity = ConformedDimension.__table__.columns
    binding = FactGroupDimensionBinding.__table__.columns
    assert not {
        "semantic_key", "data_type", "hierarchy_contract_json"
    } & set(identity.keys())
    assert not {
        "key_column_id", "grain_rank", "grain_descriptor", "compatibility",
        "allocation_rule_id",
    } & set(binding.keys())


def test_a_linked_shared_dimension_may_name_another_model_as_owner():
    """Bug-13238: a shared dimension is project-scoped. A linked one is owned by
    another model of the project; restore resolves that owner in the destination
    project, so preflight must not refuse it as a reference outside the snapshot."""
    from shared.model_snapshot.preflight import validate_snapshot_values

    model_id, other_model = str(uuid.uuid4()), str(uuid.uuid4())
    validate_snapshot_values({
        "model": {"id": model_id},
        "conformed_dimensions": [
            {"id": str(uuid.uuid4()), "project_id": str(uuid.uuid4()), "owner_model_id": other_model,
             "name": "channel_code", "display_name": "Channel", "bindings": []},
            {"id": str(uuid.uuid4()), "project_id": str(uuid.uuid4()), "owner_model_id": model_id,
             "name": "city", "display_name": "City", "bindings": []},
        ],
    })
