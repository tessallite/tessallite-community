"""Local account inventory and connection repair through a real tenant schema."""
from contextlib import AsyncExitStack
import os
from uuid import uuid4

import pytest
from cryptography.fernet import InvalidToken
from sqlalchemy import select
from sqlalchemy.engine import make_url

from shared.db import session
from shared.db.models import AuditEvent, LocalUser, Project, ProjectConnection, SystemTenant
from shared.security.credential_crypto import decrypt_json, encrypt_json, encrypt_str
from shared.tenant_reset import run_tenant_migrations
from src import local_maintenance
from tests.integration.test_demo_tenant_reset_db import MIGRATIONS, isolated_database, migrate_system


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.skipif(not os.environ.get("TESSALLITE_VERSIONING_DB_URL"), reason="requires isolated PostgreSQL")
async def test_local_operator_uses_hyphenated_schema_and_repairs_only_internal_connections(monkeypatch, capsys):
    from scripts import debug_tenant_dsn

    slug = "acme-demo"
    async with isolated_database(monkeypatch) as (engine, settings), AsyncExitStack() as stack:
        stack.push_async_callback(session.evict_tenant_engine, slug)
        password, previous, hashed = (uuid4().hex for _ in range(3))
        system = make_url(settings.SYSTEM_DATABASE_URL).set(host="postgres", password=password, port=5432)
        operator = settings.model_copy(update={"SYSTEM_DATABASE_URL": system.render_as_string(hide_password=False)})
        monkeypatch.setattr(local_maintenance, "get_settings", lambda: operator)
        async with engine.begin() as conn:
            await conn.run_sync(migrate_system)
            await conn.execute(SystemTenant.__table__.insert().values(
                slug=slug, display_name="Demo", db_schema_prefix=slug,
                encrypted_db_url=encrypt_str(settings.SYSTEM_DATABASE_URL),
            ))
            await conn.run_sync(lambda sync: run_tenant_migrations(slug, sync, alembic_ini=MIGRATIONS / "alembic.ini"))
        factory = await session.get_tenant_session_factory(slug)
        async with factory() as db:
            project = Project(slug="project-demo", display_name="Demo")
            db.add_all([project, LocalUser(username="viewer", email="viewer@example.test", hashed_password=hashed)])
            await db.flush()
            internal = dict(host="postgres", username=system.username, password=previous)
            variants = dict(local=internal, external=dict(internal, host="external"),
                            other=dict(internal, username="other"), port=dict(internal, port=6543))
            for name, data in variants.items():
                db.add(ProjectConnection(project_id=project.id, display_name=name, connection_type="postgresql",
                                         encrypted_credentials=encrypt_json(data)))
            await db.commit()
        monkeypatch.setattr(debug_tenant_dsn, "SystemSessionLocal", session.SystemSessionLocal)
        await debug_tenant_dsn.main()
        await local_maintenance.run("list")
        # A failed commit must neither report success nor persist an unaudited edit.
        async with factory() as db:
            async def refuse():
                raise RuntimeError("commit refused")

            monkeypatch.setattr(db, "commit", refuse)
            with pytest.raises(RuntimeError, match="commit refused"):
                await local_maintenance._repair(db, system)
            await db.rollback()
            row = await db.scalar(select(ProjectConnection).where(ProjectConnection.display_name == "local"))
            assert decrypt_json(row.encrypted_credentials) == internal
            row.encrypted_credentials = b"unreadable"
            await db.flush()
            with pytest.raises(InvalidToken):
                await local_maintenance._repair(db, system)
            await db.rollback()
        await local_maintenance.run("repair")
        await local_maintenance.run("repair")
        output = capsys.readouterr().out
        assert output.count("Updated 1 internal connections") == 1
        assert "Updated 0 internal connections" in output
        assert slug in output and "viewer@example.test" in output
        assert f'"{slug}_meta"' in output
        assert settings.SYSTEM_DATABASE_URL not in output
        assert all(secret not in output for secret in (hashed, previous, password))
        async with factory() as db:
            connections = await db.scalars(select(ProjectConnection))
            assert {c.display_name: decrypt_json(c.encrypted_credentials) for c in connections} == {
                **variants, "local": dict(internal, password=password),
            }
            assert len((await db.scalars(select(AuditEvent).where(AuditEvent.action == "connection.update"))).all()) == 1
