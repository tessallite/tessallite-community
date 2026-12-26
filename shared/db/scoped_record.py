"""Record reads scoped to the verified parent.

Kept free of settings, sessions and authentication: the row-security compiler
uses it, and tenant migrations load that compiler while an image is built,
where no secret exists.
"""
from __future__ import annotations

from sqlalchemy import select


async def load_scoped_record(
    db, entity, record_id, *, populate_existing=False, with_for_update=False, **ownership
):
    """Read a row only through its verified parent keys, even on an identity-map hit."""
    if not ownership:
        raise ValueError("A record lookup requires an ownership key")
    if record_id is None or any(value is None for value in ownership.values()):
        return None
    stmt = select(entity)
    stmt = stmt.filter_by(id=record_id, **ownership)
    if populate_existing:
        stmt = stmt.execution_options(populate_existing=True)
    if with_for_update:
        stmt = stmt.with_for_update()
    return await db.scalar(stmt)
