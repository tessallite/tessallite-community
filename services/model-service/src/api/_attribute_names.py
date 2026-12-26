"""Validate the dimension and measure namespace under the model definition lock."""
from collections.abc import Collection
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select, union_all

from shared.db.models import Dimension, Measure


async def assert_attribute_names_available(
    db,
    model_id: UUID,
    names: Collection[str | None],
    *,
    dimension_ids: Collection[UUID] = (),
    measure_ids: Collection[UUID] = (),
) -> None:
    folded: dict[str, str] = {}
    for name in names:
        if name is None or not name.strip():
            raise HTTPException(status_code=422, detail="An attribute name must not be empty.")
        folded[name.lower()] = name
    if len(folded) != len(names):
        raise HTTPException(status_code=422, detail="Duplicate names within the request.")

    dimension_names = select(Dimension.name).where(Dimension.model_id == model_id)
    measure_names = select(Measure.name).where(Measure.model_id == model_id)
    if dimension_ids:
        dimension_names = dimension_names.where(Dimension.id.not_in(dimension_ids))
    if measure_ids:
        measure_names = measure_names.where(Measure.id.not_in(measure_ids))
    existing = (await db.execute(union_all(dimension_names, measure_names))).scalars().all()
    taken = {name.lower() for name in existing}
    for normalized, name in folded.items():
        if normalized in taken:
            raise HTTPException(
                status_code=409,
                detail=f"An attribute named '{name}' already exists in this model.",
            )
