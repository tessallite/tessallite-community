"""Model-scoped metadata loading for redundant-join partner display."""
from __future__ import annotations

from uuid import UUID

from sqlalchemy import select

from shared.db.models import Join, ModelColumn, ModelTable
from shared.semantic.redundant_partner import compute_redundant_partners


async def load_redundant_partners(db, model_id: UUID) -> dict:
    """Load model joins / tables / columns and compute the partner map."""
    tables_result = await db.execute(
        select(ModelTable).where(ModelTable.model_id == model_id)
    )
    tables = {t.id: t for t in tables_result.scalars().all()}
    joins_result = await db.execute(
        select(Join).where(Join.model_id == model_id)
    )
    joins = list(joins_result.scalars().all())
    col_ids: set = set()
    for j in joins:
        col_ids.add(j.left_column_id)
        col_ids.add(j.right_column_id)
    columns: dict = {}
    if col_ids:
        cols_result = await db.execute(
            select(ModelColumn).where(ModelColumn.id.in_(list(col_ids)))
        )
        columns = {c.id: c for c in cols_result.scalars().all()}
    return compute_redundant_partners(joins, tables, columns)

