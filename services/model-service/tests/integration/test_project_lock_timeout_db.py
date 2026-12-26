"""PostgreSQL concurrency guard for bounded project-row definition locks."""
from __future__ import annotations

import asyncio
import os
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

_DB_URL = os.environ.get("TESSALLITE_VERSIONING_DB_URL", "")


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.skipif(not _DB_URL, reason="requires PostgreSQL")
async def test_project_lock_timeout_returns_retryable_503_without_mutation(monkeypatch):
    from shared.db import model_lock

    engine = create_async_engine(_DB_URL)
    schema = f"project_lock_{uuid4().hex[:12]}"
    project_id = uuid4()
    try:
        async with engine.begin() as admin:
            await admin.execute(text(f'CREATE SCHEMA "{schema}"'))
            await admin.execute(text(f'SET LOCAL search_path TO "{schema}"'))
            await admin.execute(text(
                "CREATE TABLE projects (id uuid PRIMARY KEY, slug text NOT NULL)"
            ))
            await admin.execute(
                text("INSERT INTO projects (id, slug) VALUES (:id, :slug)"),
                {"id": project_id, "slug": "locked-project"},
            )

        async with engine.connect() as holder_connection, engine.connect() as waiter_connection:
            for connection in (holder_connection, waiter_connection):
                await connection.execute(text(f'SET search_path TO "{schema}"'))
                await connection.commit()
            holder = AsyncSession(bind=holder_connection, expire_on_commit=False)
            waiter = AsyncSession(bind=waiter_connection, expire_on_commit=False)
            monkeypatch.setattr(
                model_lock,
                "get_settings",
                lambda: SimpleNamespace(MODEL_DEFINITION_LOCK_TIMEOUT_SECONDS=1),
            )
            try:
                await holder.begin()
                await waiter.begin()
                await holder.execute(
                    text("SELECT id FROM projects WHERE id = :id FOR KEY SHARE"),
                    {"id": project_id},
                )
                started = time.monotonic()
                with pytest.raises(HTTPException) as raised:
                    await asyncio.wait_for(
                        model_lock._acquire_project_definition_lock(waiter, project_id),
                        timeout=5,
                    )
                elapsed = time.monotonic() - started
                assert raised.value.status_code == 503
                assert 0.5 <= elapsed < 4
            finally:
                await waiter.rollback()
                await holder.rollback()
                await waiter.close()
                await holder.close()

        async with engine.connect() as check:
            await check.execute(text(f'SET search_path TO "{schema}"'))
            result = await check.execute(
                text("SELECT slug FROM projects WHERE id = :id"),
                {"id": project_id},
            )
            assert result.scalar_one() == "locked-project"
    finally:
        async with engine.begin() as admin:
            await admin.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()
