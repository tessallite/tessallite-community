"""Bug-10551: a project imported without credentials marks its connections.

Real PostgreSQL: export a project (no credentials), import it as a new project,
then read the stored connection back. It must be an import placeholder that
the shared guard refuses with a clear connection error, and the import result
must list it. Before the fix the row was stored with an empty blob and no flag,
so nothing showed it and the first use failed inside the connector library.
"""
from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from shared.db.models import ProjectConnection
from shared.model_snapshot.project_rehydrator import import_project
from shared.model_snapshot.project_serialiser import export_project
from shared.source_executor import (
    UnconfiguredConnectionError,
    _guard_unconfigured,
    connection_credentials_missing,
)

from tests.integration.test_phase1_declarations_db import (  # noqa: F401
    _migrated_db,
    _seed_declarations,
)

pytestmark = [pytest.mark.integration]


@pytest.mark.asyncio
async def test_credentialless_import_marks_connection_credentials_required(_migrated_db):
    factory, _schema = _migrated_db
    async with factory() as session:
        fixture = await _seed_declarations(session)
        await session.commit()
        bundle = await export_project(
            fixture.project_id, session, tenant_slug="b10551-source",
            sections={"connections", "conformed_dimensions", "cross_model_recipes"},
        )
        assert bundle["credentials_included"] is False
        for model_snapshot in bundle["models"]:
            model_snapshot["model"]["slug"] = model_snapshot["model"]["slug"].replace("-", "_")
        bundle["project"]["slug"] = f"b10551_copy_{uuid.uuid4().hex[:10]}"
        imported = await import_project(bundle, session, mode="create", actor="b10551")
        await session.commit()

    deferred = [
        w for w in imported.get("warnings", [])
        if getattr(w, "code", None) == "project_import.connection_deferred"
    ]
    assert deferred, imported.get("warnings")

    async with factory() as session:
        conns = (await session.execute(select(ProjectConnection).where(
            ProjectConnection.project_id == uuid.UUID(imported["project_id"]),
        ))).scalars().all()
    assert conns
    for conn in conns:
        assert conn.config.get("unconfigured") is True
        assert conn.config.get("import_placeholder") is True
        assert connection_credentials_missing(conn) is True
        with pytest.raises(UnconfiguredConnectionError, match="no stored credentials"):
            _guard_unconfigured(conn)


@pytest.mark.asyncio
@pytest.mark.parametrize("config, expected", [
    ({}, 12345),
    ({"bq_max_bytes_billed": None}, None),
    ({"bq_max_bytes_billed": 77}, 77),
])
async def test_new_imported_connection_persists_its_optional_cost_cap(_migrated_db, monkeypatch, config, expected):
    from shared.config.settings import get_settings
    from shared.model_snapshot.project_rehydrator import PROJECT_EXPORT_FORMAT
    monkeypatch.setattr(get_settings(), "DEFAULT_CONNECTION_BQ_MAX_BYTES_BILLED", 12345)
    factory, _schema = _migrated_db
    bundle = {
        "schema_version": 2, "export_format": PROJECT_EXPORT_FORMAT,
        "credentials_included": False, "included_sections": ["connections"],
        "project": {"slug": "cap_import_" + uuid.uuid4().hex[:10], "display_name": "Cap import"},
        "connections": [{"id": str(uuid.uuid4()), "display_name": "BigQuery",
                         "connection_type": "bigquery", "config": config}],
        "models": [],
    }
    async with factory() as session:
        imported = await import_project(bundle, session, mode="create", actor="cap-test")
        await session.commit()
    async with factory() as session:
        conn = (await session.execute(select(ProjectConnection).where(
            ProjectConnection.project_id == uuid.UUID(imported["project_id"]),
        ))).scalar_one()
        assert conn.config["bq_max_bytes_billed"] == expected
        assert conn.config["unconfigured"] is True
