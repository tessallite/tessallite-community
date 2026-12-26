"""BA-06: ``aggregates[].protected`` snapshot compatibility.

* A pre-v7 snapshot has no ``protected`` key: manual aggregates import
  protected and all others unprotected (the migration 0229 rule).
* An explicit value, including an explicit opt-out, is preserved.
* The serialiser exports the field, and the format version is advanced so a
  pre-flag build rejects the bundle at the version gate instead of failing
  on an unknown column.
* A bundle exported before aggregates became model objects (migration 0313)
  carries ``aggregates[].persona_id``; it still imports, as a model-level
  aggregate.
"""
from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from shared.db.models import AggregateDefinition
from shared.model_snapshot import rehydrator, serialiser
from shared.model_snapshot.rehydrator import SnapshotVersionError, _insert_aggregates
from shared.model_snapshot.serialiser import SNAPSHOT_SCHEMA_VERSION, row_to_snapshot_dict


def _capture_db():
    db = AsyncMock()
    captured: list[dict] = []

    async def _execute(stmt):
        try:
            captured.append(dict(stmt.compile().params))
        except Exception:
            pass
        return MagicMock()

    db.execute = AsyncMock(side_effect=_execute)
    db._captured = captured
    return db


def _agg(**extra):
    row = {
        "id": str(uuid.uuid4()),
        "physical_table_name": "agg_seed_abcd",
        "status": "active",
        "grain": [],
        "columns": [],
    }
    row.update(extra)
    return row


async def _imported_protected(*aggs) -> list:
    db = _capture_db()
    await _insert_aggregates(uuid.uuid4(), {"aggregates": list(aggs)}, db)
    return [r["protected"] for r in db._captured if "physical_table_name" in r]


@pytest.mark.asyncio
async def test_legacy_snapshot_defaults_follow_the_migration_rule():
    assert await _imported_protected(
        _agg(creation_reason="manual"),
        _agg(creation_reason="demand"),
        _agg(creation_reason="predictive"),
        _agg(),  # no creation_reason: the ORM default is manual
    ) == [True, False, False, True]


@pytest.mark.asyncio
async def test_explicit_protection_values_are_preserved():
    assert await _imported_protected(
        _agg(creation_reason="manual", protected=False),
        _agg(creation_reason="demand", protected=True),
    ) == [False, True]


@pytest.mark.asyncio
async def test_pre_0313_bundle_with_persona_id_imports_as_model_aggregate():
    statements: list[dict] = []

    async def _execute(stmt):
        # Compile strictly: an unknown column raises CompileError, as on a real database.
        statements.append(dict(stmt.compile().params))
        return MagicMock()

    db = AsyncMock()
    db.execute = AsyncMock(side_effect=_execute)
    model_id = uuid.uuid4()
    await _insert_aggregates(
        model_id, {"aggregates": [_agg(persona_id=str(uuid.uuid4()), creation_reason="demand")]}, db,
    )
    rows = [r for r in statements if "physical_table_name" in r]
    assert len(rows) == 1
    assert rows[0]["model_id"] == model_id
    assert "persona_id" not in rows[0]


def test_serialiser_exports_the_protected_field():
    agg = AggregateDefinition(
        id=uuid.uuid4(), model_id=uuid.uuid4(), physical_table_name="agg_x_y",
        status="active", creation_reason="manual", protected=False,
    )
    assert row_to_snapshot_dict(agg)["protected"] is False


def test_format_version_advanced_for_the_new_field():
    assert SNAPSHOT_SCHEMA_VERSION >= 7


@pytest.mark.asyncio
async def test_pre_flag_reader_rejects_a_v7_bundle_before_inserting():
    db = AsyncMock()
    with patch.object(serialiser, "SNAPSHOT_SCHEMA_VERSION", 6):
        with pytest.raises(SnapshotVersionError):
            await rehydrator.rehydrate_into_live(
                uuid.uuid4(), {"schema_version": 7, "aggregates": [_agg(protected=True)]}, db,
            )
    db.execute.assert_not_awaited()
