"""Project deletion must acquire its bounded parent lock before child scans."""
from __future__ import annotations

from unittest.mock import AsyncMock
from uuid import uuid4

import pytest


@pytest.mark.asyncio
async def test_project_delete_locks_parent_before_enumerating_models(monkeypatch):
    from shared.db import model_lock
    from shared.model_snapshot.cascade_delete import delete_project_cascade

    events = []
    async def acquire(_db, project_id):
        events.append(("project-lock", project_id))

    class Result:
        def fetchall(self):
            return []

    async def execute(statement, params=None):
        events.append(("sql", str(statement).lower()))
        return Result()

    monkeypatch.setattr(model_lock, "_acquire_project_definition_lock", acquire)
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=execute)
    project_id = uuid4()

    assert await delete_project_cascade(db, project_id) == []
    assert events[0] == ("project-lock", project_id)
    assert "select id from models" in events[1][1]


@pytest.mark.asyncio
async def test_project_replace_locks_parent_before_model_replacement(monkeypatch):
    import json
    from pathlib import Path
    from types import SimpleNamespace

    from sqlalchemy import Select
    from shared.db import model_lock
    from shared.db.models import Model
    from shared.model_snapshot.project_rehydrator import import_project

    class LockReached(Exception):
        pass

    project_id = uuid4()
    calls = []
    async def acquire(_db, locked_project_id):
        calls.append(locked_project_id)
        raise LockReached

    monkeypatch.setattr(model_lock, "_acquire_project_definition_lock", acquire)
    bundle_path = Path(__file__).resolve().parents[3] / "seeds" / "acme-demo" / "project.json"
    bundle = json.loads(bundle_path.read_text())
    db = AsyncMock()
    db.execute = AsyncMock(return_value=SimpleNamespace(
        scalar_one_or_none=lambda: SimpleNamespace(id=project_id, slug="project1"),
    ))

    with pytest.raises(LockReached):
        await import_project(bundle, db, mode="replace", project_slug_override="project1")

    assert calls == [project_id]
    # Tenant advisory locks and project/recipient lookups can precede the
    # parent lock. No child model read or mutation may precede it.
    for call in db.execute.await_args_list:
        statement = call.args[0]
        assert isinstance(statement, Select)
        assert Model.__table__ not in statement.get_final_froms()
    db.flush.assert_not_awaited()
    db.delete.assert_not_awaited()
