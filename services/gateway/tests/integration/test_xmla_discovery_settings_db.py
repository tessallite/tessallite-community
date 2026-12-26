"""XMLA discovery from a startup snapshot of persisted system settings."""
from __future__ import annotations

import os

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from shared.config import bootstrap, resolver
from shared.config.settings import get_settings
from shared.db.models import SystemSetting
from src.dax.mdschema import _rows_datasources


@pytest.mark.suite_gate_required
@pytest.mark.asyncio
async def test_discovery_uses_public_endpoint_only_for_inherited_defaults(monkeypatch):
    url = os.environ.get("TESSALLITE_VERSIONING_DB_URL")
    if not url:
        pytest.skip("Requires disposable PostgreSQL")
    monkeypatch.setattr(resolver, "_cache", resolver._ScopeCache())
    monkeypatch.setattr(bootstrap, "_SNAPSHOT", {})
    monkeypatch.setattr(bootstrap, "_EXPLICIT", {})
    monkeypatch.setattr(bootstrap, "_LOADED", False)
    monkeypatch.setattr(get_settings(), "GATEWAY_XMLA_PUBLIC_URL", "https://public.example/")
    key = "xmla.datasource_url_fallback"
    old = "http://localhost:8080/api/v1/xmla/"
    public = "https://public.example/api/v1/xmla/"
    proxy = "https://proxy.example/xmla/"
    engine = create_async_engine(url, execution_options={
        "schema_translate_map": {"tess_system": "pg_temp"},
    })
    try:
        async with engine.connect() as connection:
            await connection.run_sync(SystemSetting.__table__.create)
            async with AsyncSession(connection) as session:
                row = SystemSetting(key=key)
                session.add(row)
                for actor, value, expected in (
                    ("bootstrap", old, public),
                    ("seeder", old, public),
                    ("admin@example.test", proxy, proxy),
                    ("admin@example.test", old, old),
                    (None, old, old),
                    ("bootstrap", proxy, proxy),
                ):
                    row.updated_by, row.value_json = actor, value
                    await session.flush()
                    bootstrap.clear_snapshot()
                    resolver.clear_cache()
                    resolved = await resolver.get_setting(key, system_session=session)
                    assert resolved == ("" if expected == public else expected)
                    await bootstrap.refresh_system_snapshot(session=session)
                    assert _rows_datasources("")[0]["URL"] == expected

                # Bug-14812: a seeded copy of a default leaves the environment
                # value in charge; an operator's equal value is an override.
                ttl = "gateway.catalogue_cls_ttl"
                row = SystemSetting(key=ttl, value_json=60)
                session.add(row)
                for actor, explicit in (("seeder", None), ("admin@example.test", 60)):
                    row.updated_by = actor
                    await session.flush()
                    bootstrap.clear_snapshot()
                    await bootstrap.refresh_system_snapshot(session=session)
                    assert bootstrap.system_snapshot_get_explicit(ttl) == explicit
    finally:
        await engine.dispose()
