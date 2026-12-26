"""Bug-10070 — an allow-listed model gets its operational context derived
even when nobody has opened the model-context dialog.

Live case: all five allow-listed models of project1 had no
project_agent_model_contexts row, so the planner prompt carried the
"operational context unavailable" note on every turn. Derivation only refreshed EXISTING rows, and a row
only existed after a manual save in the dialog.

Test escape: derive_model_context returned None for a missing row; nothing
exercised the allow-listed-but-never-opened path. Guard: these tests. Tier: T1.
"""
from __future__ import annotations

import logging
import types
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from shared.db.models import ProjectAgentModelContext
from src.derived import context as C
from src.prompt import assembler as A

PROJECT_ID = uuid.uuid4()
MODEL_ID = uuid.uuid4()


def _empty_result():
    r = MagicMock()
    r.scalars.return_value.all.return_value = []
    r.all.return_value = []
    return r


@pytest.mark.asyncio
async def test_derivation_creates_the_row_for_an_allow_listed_model():
    db = AsyncMock()
    # get() call order inside derive_model_context: context row (missing),
    # allow-list row (present), then Model inside _calendar_aliases (absent).
    db.get = AsyncMock(side_effect=[None, types.SimpleNamespace(), None])
    db.execute = AsyncMock(return_value=_empty_result())
    db.add = MagicMock()

    record = await C.derive_model_context(db, PROJECT_ID, MODEL_ID)

    assert isinstance(record, ProjectAgentModelContext)
    assert record.project_id == PROJECT_ID and record.model_id == MODEL_ID
    assert record.derived_at is not None
    db.add.assert_called_once_with(record)
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_derivation_still_skips_a_model_that_is_not_allow_listed(caplog):
    db = AsyncMock()
    db.get = AsyncMock(return_value=None)
    db.add = MagicMock()

    with caplog.at_level(logging.WARNING, logger="src.derived.context"):
        record = await C.derive_model_context(db, PROJECT_ID, MODEL_ID)

    assert record is None
    db.add.assert_not_called()
    assert any("not allow-listed" in rec.message for rec in caplog.records)


@pytest.mark.asyncio
async def test_refresh_all_derives_every_allow_listed_model_not_only_existing_rows():
    other = uuid.uuid4()
    allow_result = MagicMock()
    allow_result.scalars.return_value.all.return_value = [MODEL_ID, other]
    db = AsyncMock()
    db.execute = AsyncMock(return_value=allow_result)
    derived = types.SimpleNamespace(model_id=MODEL_ID)

    with patch.object(C, "derive_model_context", AsyncMock(return_value=derived)) as fake:
        rows = await C.derive_all_for_project(db, PROJECT_ID)

    assert [c.args[2] for c in fake.await_args_list] == [MODEL_ID, other]
    assert all(c.kwargs == {"persist": False} for c in fake.await_args_list)
    assert rows == [derived, derived]
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_allow_list_replace_derives_context_for_every_listed_model():
    from src.api import agent_config as api

    ids = [uuid.uuid4(), uuid.uuid4()]
    db = AsyncMock()
    db.get = AsyncMock(
        side_effect=lambda _cls, mid: types.SimpleNamespace(
            project_id=PROJECT_ID, deployed_version_id=uuid.uuid4(), slug=f"m-{mid}"
        )
    )
    db.execute = AsyncMock(return_value=_empty_result())
    db.add = MagicMock()

    async def _db(_tenant_id):
        yield db

    user = types.SimpleNamespace(tenant_id="t", user_id=uuid.uuid4())
    with patch.object(api, "get_tenant_db", _db), \
         patch.object(api, "_require_project_modeller", AsyncMock()), \
         patch.object(api, "derive_model_context", AsyncMock()) as fake:
        out = await api.replace_allow_list(
            PROJECT_ID, api.AllowListReplace(model_ids=ids), user
        )

    assert out == ids
    assert [c.args[2] for c in fake.await_args_list] == ids


@pytest.mark.asyncio
async def test_assembler_derives_missing_context_without_writes(caplog):
    model = MagicMock()
    model.id = MODEL_ID
    model.slug = "m"
    model.display_name = "M"
    model.glossary_max_distinct = 20
    models_result = MagicMock()
    models_result.scalars.return_value.all.return_value = [model]

    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[models_result, _empty_result()] + [_empty_result()] * 40)
    db.get = AsyncMock(side_effect=[None, MagicMock(), None])
    db.add = MagicMock()

    snapshot = {"dimensions": [{"name": "region"}]}
    with patch.object(A, "_deployed_semantics", AsyncMock(return_value=([], [], [], snapshot))), \
         caplog.at_level(logging.WARNING, logger="src.prompt.assembler"):
        profiles = await A._load_model_profiles(db, PROJECT_ID, [MODEL_ID])

    assert profiles[0].dimension_aliases == [{"alias": "region", "canonical": "region", "is_base": True}]
    assert profiles[0].context_available is True
    assert not any("No ProjectAgentModelContext" in rec.message for rec in caplog.records)
    db.add.assert_not_called()
    db.commit.assert_not_awaited()
