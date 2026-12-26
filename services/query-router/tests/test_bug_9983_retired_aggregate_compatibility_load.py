"""Field compatibility reads the model definition and nothing else.

Bug-9983 kept retired aggregate history out of the request-time compatibility
load. Bug-10957 removes the aggregate inventory from that load altogether:
aggregates change how fast a query is answered, never whether it is valid.

The load also follows one rule for which definition it reads: a deployed model
is read from its deployed version and refused when that version cannot be
read; only a model that was never deployed is read from its draft rows.
"""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from result_fakes import ScalarResult
from shared.db.models import AggregateColumn, AggregateDefinition, ModelVersion
from src.api.routes import _load_field_compatibility_metadata


class _ScalarRows:
    """Result fake whose ``scalars()`` hands back a separate scalar view.

    Returning the receiver here would let this test keep passing if the code
    under test used a Result-only accessor after the scalar projection, which
    fails against a real SQLAlchemy Result (Bug-9012).
    """

    def __init__(self, rows):
        self._rows = list(rows)

    def scalars(self):
        return ScalarResult(self._rows)


class _CompatibilityDB:
    def __init__(self, snapshot=None, *, version_exists=True):
        self.snapshot = snapshot
        self.version_exists = version_exists
        self.statements = []

    async def get(self, model, _row_id):
        assert model is ModelVersion
        if not self.version_exists:
            return None
        return SimpleNamespace(snapshot_json=self.snapshot)

    async def execute(self, statement):
        self.statements.append(statement)
        entity = statement.column_descriptions[0]["entity"]
        assert entity not in (AggregateDefinition, AggregateColumn), (
            "field compatibility must not read the aggregate inventory"
        )
        return _ScalarRows([SimpleNamespace(id=uuid4(), draft=True)])


@pytest.mark.asyncio
async def test_a_deployed_model_is_read_from_its_version_and_no_aggregate_is_loaded():
    measure_id = str(uuid4())
    db = _CompatibilityDB({
        "measures": [{"id": measure_id}],
        # A version snapshot may still list aggregates; they are not read.
        "aggregates": [{"id": str(uuid4()), "status": "fresh", "grain": []}],
    })

    result = await _load_field_compatibility_metadata(uuid4(), uuid4(), db)

    assert db.statements == []
    assert len(result) == 6  # measures, dimensions, tables, columns, joins, UDAs
    assert [str(row.id) for row in result[0]] == [measure_id]
    assert result[1:] == ([], [], [], [], [])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "db",
    [
        _CompatibilityDB(version_exists=False),
        _CompatibilityDB(None),
        _CompatibilityDB({}),
        _CompatibilityDB({"joins": [{"id": "j"}]}),
        _CompatibilityDB("not a snapshot"),
    ],
    ids=["version missing", "no snapshot", "empty snapshot", "no fields", "not a mapping"],
)
async def test_a_deployed_model_with_an_unreadable_version_is_refused(db):
    """Never answered from the draft rows, which may have moved on."""
    with pytest.raises(HTTPException) as refusal:
        await _load_field_compatibility_metadata(uuid4(), uuid4(), db)
    assert refusal.value.status_code == 409
    assert db.statements == []


@pytest.mark.asyncio
async def test_a_model_that_was_never_deployed_is_read_from_its_draft_rows():
    db = _CompatibilityDB()
    result = await _load_field_compatibility_metadata(uuid4(), None, db)
    assert len(result) == 6
    assert len(db.statements) == 6
    assert all(row.draft for family in result for row in family)
