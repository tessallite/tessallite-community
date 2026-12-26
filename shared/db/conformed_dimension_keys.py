"""Scoped peer types for writes to a shared dimension declaration."""
from uuid import UUID

from sqlalchemy import select

from shared.db.models import Dimension, FactGroupDimensionBinding, Model, ModelColumn
from shared.semantic.conformed_binding import conformed_key_kind


async def peer_conformed_key_kinds(
    db, *, project_id: UUID, identity_id: UUID, replaced_ids: set[UUID] | None = None,
    replaced_model_id: UUID | None = None,
) -> set[str | None]:
    peers = (
        select(ModelColumn.data_type)
        .select_from(FactGroupDimensionBinding)
        .join(Model, Model.id == FactGroupDimensionBinding.model_id)
        .outerjoin(Dimension, (Dimension.id == FactGroupDimensionBinding.dimension_id) & (Dimension.model_id == Model.id))
        .outerjoin(ModelColumn, ModelColumn.id == Dimension.source_column_id)
        .where(
            FactGroupDimensionBinding.conformed_dimension_id == identity_id,
            Model.project_id == project_id,
        )
    )
    if replaced_ids:
        peers = peers.where(FactGroupDimensionBinding.id.not_in(replaced_ids))
    if replaced_model_id is not None:
        peers = peers.where(FactGroupDimensionBinding.model_id != replaced_model_id)
    return {conformed_key_kind(data_type) for data_type in (await db.execute(peers)).scalars()}
