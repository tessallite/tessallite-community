"""T20-DEEP-AUDIT F08: an ordinary request for a composite measure honours the
caller's expected-deployment assertion like every other program entry point."""
from __future__ import annotations

import types
import uuid
from unittest.mock import AsyncMock

import pytest

from src.ir.logical_query import UnsupportedComposedQueryError
from src.semantic import snapshot_resolver as sr
from src.semantic import ordinary_programs

HOME, OTHER = str(uuid.uuid4()), str(uuid.uuid4())
V_HOME, V_OTHER = str(uuid.uuid4()), str(uuid.uuid4())
PROJECT = uuid.uuid4()
MODELS = {
    HOME: types.SimpleNamespace(id=uuid.UUID(HOME), project_id=PROJECT, display_name="Home",
                                deployed_version_id=V_HOME, deploy_epoch=3),
    OTHER: types.SimpleNamespace(id=uuid.UUID(OTHER), project_id=PROJECT, display_name="Other",
                                 deployed_version_id=V_OTHER, deploy_epoch=5),
}
SELECTED = types.SimpleNamespace(
    model=MODELS[HOME],
    semantic_program={"operands": [{"model_id": HOME}, {"model_id": OTHER}]},
)


def _db():
    async def execute(statement):
        values = set(statement.compile().params.values())
        found = next((m for m in MODELS.values() if {m.id, m.project_id} <= values), None)
        return types.SimpleNamespace(scalar_one_or_none=lambda: found)

    return types.SimpleNamespace(execute=execute)


def _expected(**overrides):
    rows = {HOME: (V_HOME, 3), OTHER: (V_OTHER, 5), **overrides}
    return {m: {"model_id": m, "deployed_version_id": v, "deploy_epoch": e} for m, (v, e) in rows.items() if v}


@pytest.fixture(autouse=True)
def _program(monkeypatch):
    monkeypatch.setattr(ordinary_programs, "_ordinary_composite_measure_program", AsyncMock(return_value=SELECTED))


@pytest.mark.asyncio
async def test_matching_assertion_passes_and_no_assertion_is_unchanged():
    assert await sr.resolve_ordinary_composite_measure_program(HOME, _db(), None, _expected()) is SELECTED
    assert await sr.resolve_ordinary_composite_measure_program(HOME, _db(), None) is SELECTED


@pytest.mark.asyncio
@pytest.mark.parametrize("overrides", [
    {OTHER: (str(uuid.uuid4()), 5)},   # stale version of an operand model
    {HOME: (V_HOME, 2)},               # stale epoch of the home model
    {OTHER: (None, None)},             # an operand model missing from the vector
    {str(uuid.uuid4()): (str(uuid.uuid4()), 1)},  # an extra model
])
async def test_stale_missing_or_extra_bindings_are_refused(overrides):
    with pytest.raises(UnsupportedComposedQueryError):
        await sr.resolve_ordinary_composite_measure_program(HOME, _db(), None, _expected(**overrides))


@pytest.mark.asyncio
async def test_native_total_keeps_only_home_and_composite_rechecks_its_operand(monkeypatch):
    expected = _expected()
    expected[OTHER.upper()] = expected.pop(OTHER)
    native, composite = await ordinary_programs.partition_total_deployments(
        _db(), [None, SELECTED], expected,
    )
    assert native == {HOME: expected[HOME]}
    assert composite == _expected()
    monkeypatch.setattr(MODELS[OTHER], "deploy_epoch", 6)
    with pytest.raises(UnsupportedComposedQueryError, match="operand deployment changed"):
        await sr.resolve_ordinary_composite_measure_program(HOME, _db(), None, composite)
