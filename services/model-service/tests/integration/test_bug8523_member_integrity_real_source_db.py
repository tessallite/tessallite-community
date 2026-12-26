"""Bug-8523: the hierarchy member-integrity probe against a REAL source.

Every other test of ``probe_hierarchy_member_integrity`` patches
``execute_source_sql`` and ``resolve_source_connection``, so the SQL the probe
builds, qualifies and transpiles had never run against a real database. This
test seeds a denormalised geography table in a real PostgreSQL schema, points a
real ``ProjectConnection`` (encrypted credentials) at it, and runs the probe
end to end through the real connection resolver and ``shared.source_executor``.
Nothing on the probe path is mocked.

The source rows contain exactly one orphan child (a city with no country) and
one child with two parents (a city under two countries), plus clean rows, so
the assertions check the probe's actual answers, not just that it ran.

The table also carries a second pair of columns whose names differ only by
enclosing square brackets (``country``/``[country]``, ``city``/``[city]``).
The levels are bound to one pair; the other pair holds clean values. The
bracketed case also brackets the table name. The probe must read the
registered catalogue names exactly: reading the other pair finds no issues.

Skipped unless an approved disposable PostgreSQL URL is supplied:

    cd tessallite/services/model-service
    TESSALLITE_TESTING=1 \
    TESSALLITE_VERSIONING_DB_URL=postgresql+asyncpg://user:pw@127.0.0.1:5432/db \
      pytest tests/integration/test_bug8523_member_integrity_real_source_db.py -v
"""
from __future__ import annotations

import uuid
from urllib.parse import urlparse

import pytest
from sqlalchemy import delete, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from shared.db import session as sessions
from shared.db.models import (
    DataSource,
    HierarchyDefinition,
    HierarchyLevel,
    Model,
    ModelColumn,
    ModelTable,
    Project,
    ProjectConnection,
    SystemTenant,
)
from shared.security.credential_crypto import encrypt_json, encrypt_str
from shared.source_pool import close_all_pools, reset_pool_manager_state
from src.api.hierarchy_member_integrity import probe_hierarchy_member_integrity

from tests.integration.test_versioning_consistency_db import (  # noqa: E402
    _DB_URL,
    _isolated_schema,
)

pytestmark = [pytest.mark.integration]

_ROWS = [
    # (country, city)
    ("France", "Paris"),
    ("France", "Lyon"),
    ("Germany", "Berlin"),
    (None, "Atlantis"),          # orphan: no parent
    ("USA", "Springfield"),      # multiple parents ...
    ("Canada", "Springfield"),   # ... for the same child key
]


def _decoy_rows() -> list[tuple[str, str]]:
    """Clean values for the unbound pair: every child has one, non-null parent."""
    return [(f"Parent {i}", f"Child {i}") for i in range(len(_ROWS))]


def _real_encrypted_credentials() -> bytes:
    parsed = urlparse((_DB_URL or "").replace("+asyncpg", ""))
    return encrypt_json({
        "host": parsed.hostname or "localhost",
        "port": parsed.port or 5432,
        "database": (parsed.path or "/").lstrip("/"),
        "user": parsed.username or "tessallite",
        "password": parsed.password or "",
    })


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no disposable versioning DB URL configured")
@pytest.mark.parametrize(
    ("table_name", "bound", "unbound"),
    [
        ("dim_geo", ("country", "city"), ("[country]", "[city]")),
        ("[dim_geo]", ("[country]", "[city]"), ("country", "city")),
    ],
    ids=["plain-names", "bracketed-names"],
)
async def test_member_integrity_probe_runs_against_real_postgresql(
    monkeypatch, table_name, bound, unbound,
):
    # A fresh schema (not the reusable pool): the test creates the source
    # table inside it.
    async with _isolated_schema() as (factory, schema):
        project_id, model_id = uuid.uuid4(), uuid.uuid4()
        conn_id, source_id, table_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        country_col, city_col = uuid.uuid4(), uuid.uuid4()
        hier_id = uuid.uuid4()

        async with factory() as db:
            columns = ", ".join(f'"{name}" text' for name in (*bound, *unbound))
            await db.execute(text(
                f'CREATE TABLE "{schema}"."{table_name}" ({columns})'
            ))
            for (country, city), (decoy_parent, decoy_child) in zip(_ROWS, _decoy_rows()):
                await db.execute(
                    text(f'INSERT INTO "{schema}"."{table_name}" VALUES (:c, :t, :dc, :dt)'),
                    {"c": country, "t": city, "dc": decoy_parent, "dt": decoy_child},
                )
            db.add(Project(
                id=project_id, slug=f"b8523-{project_id.hex[:8]}",
                display_name="Bug 8523",
            ))
            db.add(ProjectConnection(
                id=conn_id, project_id=project_id, display_name="real-pg",
                connection_type="postgresql",
                encrypted_credentials=_real_encrypted_credentials(),
                config={"schema": schema},
            ))
            db.add(Model(
                id=model_id, project_id=project_id,
                slug=f"b8523m-{model_id.hex[:8]}", display_name="Bug 8523 model",
                seed=uuid.uuid4().hex,
            ))
            db.add(DataSource(
                id=source_id, model_id=model_id, project_connection_id=conn_id,
                source_type="postgresql", display_name="source",
                default_schema=schema, config={},
            ))
            await db.flush()
            db.add(ModelTable(
                id=table_id, model_id=model_id, source_id=source_id,
                table_type="dim_aggregate", physical_name=f"{schema}.{table_name}",
                alias="dim_geo", display_name="Geography",
            ))
            await db.flush()
            db.add_all([
                ModelColumn(id=country_col, model_table_id=table_id,
                            column_name=bound[0], data_type="text", is_nullable=True),
                ModelColumn(id=city_col, model_table_id=table_id,
                            column_name=bound[1], data_type="text", is_nullable=True),
            ])
            db.add(HierarchyDefinition(
                id=hier_id, model_id=model_id, name="Geography", type="explicit",
            ))
            await db.flush()
            db.add_all([
                HierarchyLevel(hierarchy_id=hier_id, name="Country", ordinal=0,
                               key_attribute_id=country_col,
                               key_attribute_source="physical_column"),
                HierarchyLevel(hierarchy_id=hier_id, name="City", ordinal=1,
                               key_attribute_id=city_col,
                               key_attribute_source="physical_column"),
            ])
            await db.commit()

        # The production caller passes the tenant slug; the source pool
        # refuses to hand out a connection without one, and every source
        # statement is admitted only for an active tenant in the system
        # registry, read through ``SystemSessionLocal``.
        tenant_slug = f"b8523-{uuid.uuid4().hex[:12]}"
        system_engine = create_async_engine(_DB_URL, future=True)
        system_factory = async_sessionmaker(system_engine, expire_on_commit=False)
        monkeypatch.setattr(sessions, "SystemSessionLocal", system_factory)
        registered = False
        try:
            async with system_engine.begin() as conn:
                await conn.execute(text("CREATE SCHEMA IF NOT EXISTS tess_system"))
                await conn.run_sync(SystemTenant.__table__.create, checkfirst=True)
            async with system_factory.begin() as system_db:
                system_db.add(SystemTenant(
                    slug=tenant_slug, display_name="Member integrity test tenant",
                    db_schema_prefix=schema, encrypted_db_url=encrypt_str(_DB_URL),
                    is_active=True,
                ))
            registered = True
            async with factory() as db:
                hier = await db.get(HierarchyDefinition, hier_id)
                result = await probe_hierarchy_member_integrity(
                    db, hier, project_id=project_id, tenant_slug=tenant_slug,
                )
        finally:
            # ``close_all_pools`` refuses new pools for the rest of the
            # process; re-enable creation so the next parametrized case runs.
            try:
                await close_all_pools()
            finally:
                reset_pool_manager_state()
            try:
                if registered:
                    async with system_factory.begin() as system_db:
                        await system_db.execute(
                            delete(SystemTenant).where(SystemTenant.slug == tenant_slug)
                        )
            finally:
                await system_engine.dispose()

        by_type = {i["issue_type"]: i for i in result.issues}
        # The probe SQL really ran: both statements executed for the one pair.
        assert "member_integrity_probe_failed" not in by_type, result.issues
        assert "member_integrity_unprobed" not in by_type, result.issues
        assert (result.pairs_total, result.pairs_scanned) == (1, 1)
        assert result.fully_scanned is True

        orphan = by_type["member_orphan_children"]["detail"]
        assert orphan["sample_keys"] == ["Atlantis"]
        assert orphan["sampled"] == 1

        multi = by_type["member_multiple_parents"]["detail"]
        assert multi["sample_keys"] == ["Springfield"]
        assert multi["sampled"] == 1
        assert set(by_type) == {"member_orphan_children", "member_multiple_parents"}
