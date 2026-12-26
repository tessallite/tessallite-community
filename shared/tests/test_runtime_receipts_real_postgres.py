"""Real PostgreSQL proof for the migrated runtime receipt boundary.

The test is opt-in because it must point at a disposable database that has
already received ``MIGRATE_MODE=runtime``.  The URL should use the runtime
application role, not the migration owner.  No test creates or drops a
database, and no production/system database is a valid target.
"""
from __future__ import annotations

import os
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, ProgrammingError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from shared.db.runtime import (
    read_execution_receipt,
    write_execution_receipt,
)
from shared.tests.real_pg import execution_receipt_draft


_DB_URL = os.environ.get("TESSALLITE_RUNTIME_RECEIPT_TEST_DB_URL", "").strip()

pytestmark = pytest.mark.skipif(
    not _DB_URL,
    reason=(
        "set TESSALLITE_RUNTIME_RECEIPT_TEST_DB_URL to a disposable runtime "
        "PostgreSQL database migrated with MIGRATE_MODE=runtime"
    ),
)


@pytest.mark.asyncio
async def test_runtime_receipt_roundtrip_and_append_only_permissions():
    engine = create_async_engine(_DB_URL, pool_pre_ping=True)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    draft = execution_receipt_draft()
    try:
        async with engine.connect() as connection:
            relation = await connection.execute(
                text("SELECT to_regclass('receipts.execution_receipts')")
            )
            assert relation.scalar_one() == "receipts.execution_receipts"

        written = await write_execution_receipt(
            draft=draft,
            session_factory=factory,
        )
        assert written.receipt_id == draft.receipt_id

        # A new session proves the acknowledged write is durable and the
        # application role can read only the immutable evidence it wrote.
        read_back = await read_execution_receipt(
            draft.receipt_id,
            tenant_id=draft.tenant_id,
            project_id=draft.project_id,
            model_id=draft.model_id,
            session_factory=factory,
        )
        assert read_back is not None
        assert read_back.payload == draft.validate()

        # The runtime store is not a public receipt catalogue: every lookup
        # remains scoped to the authenticated tenant, project, and model.
        assert (
            await read_execution_receipt(
                draft.receipt_id,
                tenant_id="another-tenant",
                project_id=draft.project_id,
                model_id=draft.model_id,
                session_factory=factory,
            )
            is None
        )
        assert (
            await read_execution_receipt(
                draft.receipt_id,
                tenant_id=draft.tenant_id,
                project_id=uuid.uuid4(),
                model_id=draft.model_id,
                session_factory=factory,
            )
            is None
        )
        assert (
            await read_execution_receipt(
                draft.receipt_id,
                tenant_id=draft.tenant_id,
                project_id=draft.project_id,
                model_id=uuid.uuid4(),
                session_factory=factory,
            )
            is None
        )

        async with factory() as session:
            with pytest.raises(DBAPIError):
                await session.execute(
                    text(
                        "UPDATE receipts.execution_receipts "
                        "SET user_identity = 'tampered' WHERE receipt_id = :id"
                    ),
                    {"id": str(draft.receipt_id)},
                )
                await session.commit()
            await session.rollback()

            with pytest.raises(DBAPIError):
                await session.execute(text("TRUNCATE receipts.execution_receipts"))
                await session.commit()
            await session.rollback()

            with pytest.raises(DBAPIError):
                await session.execute(
                    text(
                        "DELETE FROM receipts.execution_receipts "
                        "WHERE receipt_id = :id"
                    ),
                    {"id": str(draft.receipt_id)},
                )
                await session.commit()
            await session.rollback()
    finally:
        await engine.dispose()



@pytest.mark.asyncio
async def test_runtime_application_role_cannot_create_or_mutate_schema():
    engine = create_async_engine(_DB_URL, pool_pre_ping=True)
    try:
        async with engine.begin() as connection:
            with pytest.raises((DBAPIError, ProgrammingError)):
                await connection.execute(
                    text("CREATE TABLE receipts.runtime_app_must_not_ddl (id int)")
                )
    finally:
        await engine.dispose()
