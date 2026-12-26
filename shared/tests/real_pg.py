"""Helpers for the opt-in real-PostgreSQL suites.

Each real-PostgreSQL suite skips when its DSN variable is unset, so a local run
without a scratch database stays green. In CI that skip hides a wiring gap: the
suite silently stops running. ``.github/scripts/ci_runtime_db.sh`` therefore
exports ``TESSALLITE_CI_REAL_PG=1`` next to the DSNs it provides; with that set,
a missing DSN fails the test instead (Bug-10525).
"""
from __future__ import annotations

import os
import uuid
from collections.abc import Mapping
from contextlib import asynccontextmanager

import pytest
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from shared.db.models import SystemSetting, SystemTenant
from shared.db.runtime import ExecutionReceiptDraft
from shared.security.credential_crypto import encrypt_str

CI_PROMISE_VAR = "TESSALLITE_CI_REAL_PG"


def require_real_pg_urls(*names: str) -> tuple[str, ...]:
    """The DSNs named by *names*; skip when unset, fail when CI promised them."""
    values = tuple(os.environ.get(name, "").strip() for name in names)
    missing = [name for name, value in zip(names, values) if not value]
    if missing:
        if os.environ.get(CI_PROMISE_VAR, "").strip() == "1":
            pytest.fail(
                f"{CI_PROMISE_VAR}=1 promises a real PostgreSQL database, but "
                f"{', '.join(missing)} is not set; this suite would silently skip.",
                pytrace=False,
            )
        pytest.skip(f"set {', '.join(missing)} to run against a scratch PostgreSQL")
    return values


@asynccontextmanager
async def registered_tenant_authority(
    url: str,
    monkeypatch,
    *,
    tenant_id: str | None = None,
    schema_prefix: str | None = None,
    system_settings: Mapping[str, object] | None = None,
):
    """Supply live tenant and settings tables in a test-owned disposable database.

    Optional settings are committed for independent request sessions and
    restored on exit. The resolver cache follows the fixture's session factory.
    """
    from shared.config import resolver
    from shared.db import session

    slug = tenant_id or f"source-fixture-{uuid.uuid4().hex}"
    engine = create_async_engine(url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    overrides = dict(system_settings or {})
    settings = SystemSetting.__table__
    selected_settings = settings.c.key.in_(tuple(overrides))
    original_settings = []
    try:
        async with engine.begin() as conn:
            await conn.execute(text("CREATE SCHEMA IF NOT EXISTS tess_system"))
            await conn.run_sync(SystemTenant.__table__.create, checkfirst=True)
            await conn.run_sync(settings.create, checkfirst=True)
        async with factory.begin() as db:
            db.add(SystemTenant(
                slug=slug, display_name=slug, db_schema_prefix=schema_prefix or slug,
                encrypted_db_url=encrypt_str(url),
            ))
            if overrides:
                rows = await db.execute(select(settings).where(selected_settings))
                original_settings = [dict(row) for row in rows.mappings()]
                for key, value in overrides.items():
                    await db.merge(SystemSetting(key=key, value_json=value))
        try:
            monkeypatch.setattr(session, "SystemSessionLocal", factory)
            with monkeypatch.context() as cache_scope:
                cache_scope.setattr(resolver, "_cache", resolver._ScopeCache())
                yield slug
        finally:
            async with factory.begin() as db:
                await db.execute(delete(SystemTenant).where(SystemTenant.slug == slug))
                if overrides:
                    await db.execute(settings.delete().where(selected_settings))
                    if original_settings:
                        await db.execute(settings.insert(), original_settings)
    finally:
        await engine.dispose()


def execution_receipt_draft() -> ExecutionReceiptDraft:
    """A receipt draft with fresh ids, as the runtime receipt suites write it."""
    tenant_id = "runtime-test"
    project_id = uuid.uuid4()
    model_id = uuid.uuid4()
    receipt_id = uuid.uuid4()
    return ExecutionReceiptDraft(
        tenant_id=tenant_id,
        project_id=project_id,
        model_id=model_id,
        user_identity="runtime-test@example.invalid",
        protocol="jdbc",
        client_kind="jdbc",
        receipt_id=receipt_id,
        payload={
            "schema_version": 1,
            "scope": {
                "tenant_id": tenant_id,
                "project_id": str(project_id),
                "model_id": str(model_id),
            },
            "binding": {
                "deployed_version_id": None,
                "measures": [],
                "dimensions": [],
                "grain": [],
            },
            "security": {
                "persona_id": None,
                "rule_ids": [],
                "policy_hash": None,
                "default_filters": {},
            },
            "request": {"protocol": "jdbc", "filters": []},
            "route": {"type": "source", "cache_status": None},
            "observation": {
                "elapsed_ms": 1,
                "rows_returned": 0,
                "bytes_processed": 0,
            },
        },
    )
