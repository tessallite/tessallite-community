"""Bug-9310 against real PostgreSQL: schema creation knows what it created,
and the release drops only those schemas, and only while they are empty."""
import asyncio
import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from shared.db.models import SystemBase, SystemTenant, SystemAuditEvent
from shared.schemas.pydantic_models import TenantCreate
from src.api import tenants
from src.api._tenant_schemas import create_tenant_schemas, release_tenant_schemas
from src.auth.middleware import CurrentUser
from .test_versioning_consistency_db import _DB_URL

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured"),
]


async def _schemas(engine, slug: str) -> set[str]:
    async with engine.connect() as conn:
        rows = await conn.execute(
            text("SELECT schema_name FROM information_schema.schemata WHERE schema_name LIKE :p"),
            {"p": f"{slug}\\_%"},
        )
        return {r[0] for r in rows}


async def _drop(engine, slug: str) -> None:
    async with engine.begin() as conn:
        for name in (f"{slug}_meta", f"{slug}_aggregates"):
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{name}" CASCADE'))


async def test_a_new_tenant_creates_and_releases_both_schemas():
    slug = f"t9310_{uuid.uuid4().hex[:10]}"
    engine = create_async_engine(_DB_URL)
    try:
        created = await create_tenant_schemas(_DB_URL, slug)
        assert created == [f"{slug}_meta", f"{slug}_aggregates"]
        assert await _schemas(engine, slug) == set(created)

        assert await release_tenant_schemas(_DB_URL, created) == []
        assert await _schemas(engine, slug) == set()
    finally:
        await _drop(engine, slug)
        await engine.dispose()


async def test_a_pre_existing_schema_is_reused_and_never_released():
    slug = f"t9310_{uuid.uuid4().hex[:10]}"
    engine = create_async_engine(_DB_URL)
    try:
        async with engine.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{slug}_meta"'))

        created = await create_tenant_schemas(_DB_URL, slug)
        assert created == [f"{slug}_aggregates"]

        await release_tenant_schemas(_DB_URL, created)
        assert await _schemas(engine, slug) == {f"{slug}_meta"}
    finally:
        await _drop(engine, slug)
        await engine.dispose()


async def test_a_schema_that_gained_objects_is_kept_and_reported():
    slug = f"t9310_{uuid.uuid4().hex[:10]}"
    engine = create_async_engine(_DB_URL)
    try:
        created = await create_tenant_schemas(_DB_URL, slug)
        async with engine.begin() as conn:
            await conn.execute(text(f'CREATE TABLE "{slug}_meta".kept (id int)'))

        left = await release_tenant_schemas(_DB_URL, created)

        assert left == [f"{slug}_meta"]
        assert await _schemas(engine, slug) == {f"{slug}_meta"}
    finally:
        await _drop(engine, slug)
        await engine.dispose()


@pytest.mark.parametrize("owner_fails", [False, True], ids=["commit", "compensation"])
async def test_overlapping_creates_keep_schema_ownership_through_completion(monkeypatch, owner_fails):
    """Bug-12364 / F1: a second replica cannot reuse schemas before commit or during rollback
    cleanup. A failed owner releases the slug so a retry provisions safely.
    """
    slug = f"t9310_{uuid.uuid4().hex[:10]}"
    other_slug = f"t9310_other_{uuid.uuid4().hex[:10]}"
    registry = f"tenant_registry_{uuid.uuid4().hex}"
    boot = create_async_engine(_DB_URL)
    # Independent pools model two replicas, with a private system registry.
    engines = [create_async_engine(
        _DB_URL, execution_options={"schema_translate_map": {"tess_system": registry}},
    ) for _ in range(2)]
    factories = [async_sessionmaker(e, expire_on_commit=False) for e in engines]
    paused, resume = asyncio.Event(), asyncio.Event()
    real_audit = tenants.system_audit
    owner = None

    async def unlimited(*args, **kwargs):
        # Prove the provisioning lock does not depend on the edition cap.
        return None

    async def audit(db, **kwargs):
        await real_audit(db, **kwargs)
        if db is owner:
            if owner_fails:
                raise RuntimeError("injected audit failure")
            paused.set()
            await resume.wait()

    async def release(db_url, created):
        # The owner has already rolled back its registry transaction here.
        paused.set()
        await resume.wait()
        return await release_tenant_schemas(db_url, created)

    monkeypatch.setattr(tenants, "enforce_create_cap", unlimited)
    monkeypatch.setattr(tenants, "system_audit", audit)
    monkeypatch.setattr(tenants, "release_tenant_schemas", release)
    admin = CurrentUser(user_id="root", tenant_id="__system__", email="root@x", role="system_admin")

    async def create(db, name=slug):
        return await tenants.create_tenant(
            TenantCreate(slug=name, display_name=name),
            SimpleNamespace(client=None, headers={}), db, admin,
        )

    task = None
    try:
        async with boot.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{registry}"'))
        async with engines[0].begin() as conn:
            await conn.run_sync(lambda sync: SystemBase.metadata.create_all(
                sync, tables=[SystemTenant.__table__, SystemAuditEvent.__table__],
            ))
        async with factories[0]() as first, factories[1]() as second:
            owner = first
            task = asyncio.create_task(create(first))
            contender = None
            try:
                await asyncio.wait_for(paused.wait(), 10)
                contender = asyncio.create_task(create(second))
                done, _ = await asyncio.wait({contender}, timeout=5)
                assert contender in done, "overlap must be rejected before the owner completes"
                with pytest.raises(HTTPException) as busy:
                    await contender
                assert busy.value.status_code == 409
                assert "being provisioned" in busy.value.detail
                assert await _schemas(boot, slug) == {f"{slug}_meta", f"{slug}_aggregates"}
                assert (await second.execute(select(SystemTenant.id).where(SystemTenant.slug == slug))).scalar_one_or_none() is None
                await second.rollback()

                # Different slugs remain independent while this owner is paused.
                assert (await create(second, other_slug)).slug == other_slug
                resume.set()
                if owner_fails:
                    with pytest.raises(RuntimeError, match="injected audit failure"):
                        await asyncio.wait_for(task, 10)
                    assert await _schemas(boot, slug) == set()
                    assert (await create(second)).slug == slug
                else:
                    assert (await asyncio.wait_for(task, 10)).slug == slug
                    with pytest.raises(HTTPException) as duplicate:
                        await create(second)
                    assert duplicate.value.status_code == 409
                    assert "already exists" in duplicate.value.detail
                assert (await second.execute(select(SystemTenant.id).where(SystemTenant.slug == slug))).scalar_one() is not None
                assert await _schemas(boot, slug) == {f"{slug}_meta", f"{slug}_aggregates"}
            finally:
                # Release the owner BEFORE closing either session. Without the
                # admission lock, the contender can wait on its uncommitted row;
                # cancelling/closing that connection first can stall teardown.
                resume.set()
                pending = [task, *([contender] if contender is not None else [])]
                await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), 10)
    finally:
        resume.set()
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        for engine in engines:
            await engine.dispose()
        await _drop(boot, slug)
        await _drop(boot, other_slug)
        async with boot.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{registry}" CASCADE'))
        await boot.dispose()
