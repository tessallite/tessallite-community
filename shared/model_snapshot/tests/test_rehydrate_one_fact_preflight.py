"""FactGroup ownership is checked before snapshot rows are rehydrated."""
from __future__ import annotations

import uuid

import pytest

from shared.model_snapshot.rehydrator import (
    OneFactViolationError,
    SnapshotSchemaError,
    rehydrate_into_live,
)


def _table(table_type, name, *, table_id=None, **extra):
    return {
        "id": table_id or str(uuid.uuid4()),
        "table_type": table_type,
        "physical_name": name,
        **extra,
    }


def _snapshot(tables, *, fact_groups=None):
    snapshot = {"schema_version": 12, "tables": tables}
    if fact_groups is not None:
        snapshot["fact_groups"] = fact_groups
    return snapshot


def _group(group_id, *table_ids):
    return {
        "id": group_id,
        "table_bindings": [
            {"id": str(uuid.uuid4()), "model_table_id": table_id}
            for table_id in table_ids
        ],
    }


@pytest.mark.asyncio
async def test_unowned_canonical_facts_raise_before_db():
    snap = _snapshot([_table("fact", "sales"), _table("fact", "orders")])
    with pytest.raises(OneFactViolationError, match="exactly one FactGroup owner"):
        await rehydrate_into_live(uuid.uuid4(), snap, None)


@pytest.mark.asyncio
async def test_fact_ownership_violation_is_a_snapshot_schema_error():
    snap = _snapshot([_table("fact", "a"), _table("fact", "b")])
    with pytest.raises(SnapshotSchemaError):
        await rehydrate_into_live(uuid.uuid4(), snap, None)


@pytest.mark.asyncio
async def test_single_fact_with_owner_passes_preflight():
    fact_id = str(uuid.uuid4())
    snap = _snapshot(
        [_table("fact", "sales", table_id=fact_id)],
        fact_groups=[_group(str(uuid.uuid4()), fact_id)],
    )
    with pytest.raises(Exception) as exc:
        await rehydrate_into_live(uuid.uuid4(), snap, None)
    assert not isinstance(exc.value, OneFactViolationError)


@pytest.mark.asyncio
async def test_three_canonical_facts_can_share_one_group():
    fact_ids = [str(uuid.uuid4()) for _ in range(3)]
    snap = _snapshot(
        [
            _table("fact", "sales", table_id=fact_ids[0]),
            _table("fact", "orders", table_id=fact_ids[1]),
            _table("fact", "returns", table_id=fact_ids[2]),
        ],
        fact_groups=[_group(str(uuid.uuid4()), *fact_ids)],
    )
    with pytest.raises(Exception) as exc:
        await rehydrate_into_live(uuid.uuid4(), snap, None)
    assert not isinstance(exc.value, OneFactViolationError)


@pytest.mark.asyncio
async def test_alias_occurrence_can_be_owned_by_another_group():
    canonical_id = str(uuid.uuid4())
    alias_id = str(uuid.uuid4())
    second_fact_id = str(uuid.uuid4())
    snap = _snapshot(
        [
            _table(
                "fact",
                "sales",
                table_id=canonical_id,
                model_id="model",
                source_id="source",
            ),
            _table(
                "fact",
                "sales",
                table_id=alias_id,
                model_id="model",
                source_id="source",
                alias_of_table_id=canonical_id,
            ),
            _table(
                "fact",
                "orders",
                table_id=second_fact_id,
                model_id="model",
                source_id="source",
            ),
        ],
        fact_groups=[
            _group(str(uuid.uuid4()), canonical_id),
            _group(str(uuid.uuid4()), alias_id),
            _group(str(uuid.uuid4()), second_fact_id),
        ],
    )
    with pytest.raises(Exception) as exc:
        await rehydrate_into_live(uuid.uuid4(), snap, None)
    assert not isinstance(exc.value, OneFactViolationError)


@pytest.mark.asyncio
async def test_same_fact_family_twice_in_one_group_is_rejected():
    canonical_id = str(uuid.uuid4())
    alias_id = str(uuid.uuid4())
    second_fact_id = str(uuid.uuid4())
    snap = _snapshot(
        [
            _table(
                "fact",
                "sales",
                table_id=canonical_id,
                model_id="model",
                source_id="source",
            ),
            _table(
                "fact",
                "sales",
                table_id=alias_id,
                model_id="model",
                source_id="source",
                alias_of_table_id=canonical_id,
            ),
            _table(
                "fact",
                "orders",
                table_id=second_fact_id,
                model_id="model",
                source_id="source",
            ),
        ],
        fact_groups=[
            _group(str(uuid.uuid4()), canonical_id, alias_id),
            _group(str(uuid.uuid4()), second_fact_id),
        ],
    )
    with pytest.raises(OneFactViolationError, match="more than one occurrence"):
        await rehydrate_into_live(uuid.uuid4(), snap, None)
