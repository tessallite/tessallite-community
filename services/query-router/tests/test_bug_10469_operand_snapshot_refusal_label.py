"""Bug-10469: a composite operand's unavailable snapshot is refused under the
home model's label, like every other composite refusal. The operand's model may
be one the caller cannot see, so its display name must not appear.

Test escape: composite refusals were tested for their typed shape, not for which
model they name. Guard: this file. Tier: T1.
"""
from __future__ import annotations

import types
import uuid
from unittest.mock import AsyncMock, patch

import pytest

from src.semantic import snapshot_resolver
from src.ir.logical_query import DeployedSnapshotUnavailableError


@pytest.mark.asyncio
async def test_operand_snapshot_refusal_names_the_home_model_only():
    foreign = types.SimpleNamespace(
        id=uuid.uuid4(), display_name="Secret Payroll", deployed_version_id=uuid.uuid4(),
        project_id=uuid.uuid4(),
    )
    result = types.SimpleNamespace(scalar_one_or_none=lambda: foreign)
    db = types.SimpleNamespace(execute=AsyncMock(return_value=result))
    with patch.object(snapshot_resolver, "resolve_deployed_shape", AsyncMock(return_value=None)):
        with pytest.raises(DeployedSnapshotUnavailableError) as exc:
            await snapshot_resolver._operand_shape(
                db, foreign.id, model_label="Sales", project_id=foreign.project_id,
            )
    message = str(exc.value)
    assert "Secret Payroll" not in message
    assert str(foreign.id) not in message
    assert '"Sales"' in message
