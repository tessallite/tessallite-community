"""Bug-11401: a duplicate LLM config display name answers 409, not 500."""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError

from src.api import llm_config as mod

pytestmark = pytest.mark.unit


def _db(error: Exception | None) -> AsyncMock:
    db = AsyncMock()
    db.commit.side_effect = error
    return db


@pytest.mark.asyncio
async def test_duplicate_display_name_is_409():
    orig = Exception('duplicate key value violates unique constraint "uq_llm_config_project_display_name"')
    db = _db(IntegrityError("INSERT", {}, orig))
    with pytest.raises(HTTPException) as exc:
        await mod._commit_config(db)
    assert exc.value.status_code == 409
    db.rollback.assert_awaited_once()


@pytest.mark.asyncio
async def test_other_integrity_errors_are_not_masked():
    db = _db(IntegrityError("INSERT", {}, Exception("violates foreign key constraint")))
    with pytest.raises(IntegrityError):
        await mod._commit_config(db)
