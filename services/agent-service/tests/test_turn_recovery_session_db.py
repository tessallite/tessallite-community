"""A failed request session is abandoned before recovery writes the turn.

Real PostgreSQL and the real SQLAlchemy asynchronous session: rolling back
expires attached objects, and the failed transaction's row lock blocks a
second session. After ``_abandon_session`` the request's objects are still
readable without database I/O, and a fresh session updates the same row
without waiting on the failed transaction.
"""
from __future__ import annotations

import os
import uuid

import pytest
from sqlalchemy import Column, Integer, String, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import declarative_base

from src.api.conversations import _abandon_session

DB_URL = os.environ.get("TESSALLITE_VERSIONING_DB_URL")
pytestmark = pytest.mark.skipif(not DB_URL, reason="needs TESSALLITE_VERSIONING_DB_URL")

SCHEMA = f"turn_recovery_{uuid.uuid4().hex[:8]}"
Base = declarative_base()


class _Turn(Base):
    __tablename__ = "turns"
    __table_args__ = {"schema": SCHEMA}
    id = Column(Integer, primary_key=True)
    status = Column(String, nullable=False)
    answer_text = Column(String)


@pytest.mark.asyncio
async def test_abandoned_session_keeps_objects_readable_and_frees_the_row():
    engine = create_async_engine(DB_URL)
    try:
        async with engine.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{SCHEMA}"'))
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(_Turn.__table__.insert().values(id=1, status="streaming"))
        factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

        async with factory() as request_db, factory() as recovery_db:
            turn = await request_db.get(_Turn, 1)
            turn.answer_text = "unreviewed answer"
            await request_db.flush()  # the failed transaction now holds the row lock

            await _abandon_session(request_db)

            # Readable without I/O on the abandoned session.
            assert (turn.id, turn.status) == (1, "streaming")

            await recovery_db.execute(text("SET LOCAL lock_timeout = '2s'"))
            settled = await recovery_db.get(_Turn, 1)
            assert settled.answer_text is None  # the failed write was rolled back
            settled.status = "error"
            await recovery_db.commit()

        async with factory() as check_db:
            assert (await check_db.get(_Turn, 1)).status == "error"
    finally:
        async with engine.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{SCHEMA}" CASCADE'))
        await engine.dispose()
