"""Local Core operator commands. Use the model service's tenant sessions and keys."""
from __future__ import annotations

import argparse
import asyncio
import sys
from contextlib import aclosing

from sqlalchemy import select
from sqlalchemy.engine import URL, make_url

from shared.audit.logger import audit_required
from shared.config.settings import get_settings
from shared.connection_behaviour import strip_profile
from shared.db import session
from shared.db.models import LocalUser, ProjectConnection, SystemTenant
from shared.security.credential_crypto import decrypt_json, encrypt_json


async def _repair(db, system: URL) -> int:
    if system.host != "postgres" or not system.username or not system.password:
        raise ValueError("Expected a configured local Compose database")
    changed = 0
    connections = await db.scalars(
        select(ProjectConnection).where(ProjectConnection.connection_type == "postgresql")
        .order_by(ProjectConnection.id).with_for_update()
    )
    for connection in connections:
        data = decrypt_json(connection.encrypted_credentials)
        if (str(data.get("host", "")).lower() not in {system.host, "localhost", "127.0.0.1"}
                or data.get("username", data.get("user")) != system.username
                or str(data.get("port") or system.port) != str(system.port)
                or data.get("password") == system.password):
            continue
        connection.encrypted_credentials = encrypt_json({**data, "password": system.password})
        connection.config = strip_profile(connection.config)
        await audit_required(
            db, action="connection.update", severity="warn",
            target_type="connection", target_id=connection.id, target_name=connection.display_name,
            detail={"fields": ["credentials"], "credentials_changed": True,
                    "operation": "local internal connection repair"},
        )
        changed += 1
    await db.commit()
    return changed


async def run(command: str) -> None:
    settings = get_settings()
    system = make_url(settings.SYSTEM_DATABASE_URL)
    repair = command == "repair"
    if not repair:
        print(f"System admin: {settings.SYSTEM_ADMIN_EMAIL}\nPostgreSQL role: {system.username}")
        print("Passwords are private. Consult the protected tessallite/.env or reset a local user's password.")
    query = select(SystemTenant).where(SystemTenant.deletion_started_at.is_(None)).order_by(SystemTenant.slug)
    async with session.SystemSessionLocal() as registry:
        tenants = (await registry.scalars(query)).all()
    for tenant in tenants:
        if repair and not tenant.is_active:
            continue
        print(f"Tenant: {tenant.slug} ({tenant.display_name}, active={tenant.is_active})")
        sessions = session.get_tenant_db if repair else session.get_tenant_maintenance_db
        async with aclosing(sessions(tenant.slug)) as stream:
            db = await anext(stream)
            if repair:
                print(f"  Updated {await _repair(db, system)} internal connections")
            else:
                users = await db.execute(select(LocalUser.username, LocalUser.email).order_by(LocalUser.username))
                for username, email in users:
                    print(f"  {username} <{email}>")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("list", "repair"))
    args = parser.parse_args()
    try:
        asyncio.run(run(args.command))
    except Exception as exc:
        print(f"Local maintenance failed ({type(exc).__name__}). Check Core and tenant readiness.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
