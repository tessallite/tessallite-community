"""What a language model may see about a field's values (owner decision 6, Lane 10).

A field the modeller has tagged (any data tag on its source or display column) keeps
its revealing attributes out of every AI payload: minimum, maximum and example values.
Its name, description, type and counts stay visible, and untagged fields keep all of
their attributes. Tagging is a model-service feature; this module is the one place
that turns tags into that rule, and every AI payload builder (the glossary creator,
the agent's prompt and glossary cards, which the planner, narrator and judge share)
applies it. The rule narrows AI context only; query security (Persona, CLS, RLS)
still decides what data a user can query.

Row-restricted models (T20-DEEP-AUDIT F02): the stored statistics come from the
whole source table, not from any caller's rows, so on a model with an enabled row
security rule or a Persona default filter every field's values and population
statistics (including distinct counts and null ratios) are withheld. A value
allowed by name is not thereby allowed for every row.

The agent's planner is no exception: on such a model it gets no example
values of any field. Whatever filter the planner writes, the query returns
only the caller's rows.
"""
from __future__ import annotations

from typing import Iterable
from uuid import UUID

from sqlalchemy import Select, select

from shared.db.models import (
    DataTag,
    Dimension,
    Measure,
    ModelColumn,
    ModelTable,
    Persona,
    RowSecurityRule,
    data_tag_columns,
)

#: attributes that reveal values and are withheld for a tagged field.
REVEALING_ATTRIBUTES = ("min_value", "max_value", "sample_values", "top_values")


def tagged_columns_select(model_ids: Iterable[UUID]) -> Select:
    """Column ids that carry at least one data tag in the given models."""
    return (
        select(data_tag_columns.c.model_column_id)
        .join(DataTag, DataTag.id == data_tag_columns.c.tag_id)
        .where(DataTag.model_id.in_(list(model_ids)))
    )


async def tagged_column_ids(db, model_ids: Iterable[UUID]) -> set[UUID]:
    ids = list(model_ids)
    if not ids:
        return set()
    return set((await db.execute(tagged_columns_select(ids))).scalars().all())


async def row_restricted_model_ids(db, model_ids: Iterable[UUID]) -> set[UUID]:
    """Models whose rows differ between callers: an enabled row security rule or a
    Persona with default filters."""
    ids = list(model_ids)
    if not ids:
        return set()
    ruled = select(RowSecurityRule.model_id).where(
        RowSecurityRule.model_id.in_(ids), RowSecurityRule.is_enabled.is_(True),
    )
    restricted = set((await db.execute(ruled)).scalars().all())
    personas = await db.execute(
        select(Persona.model_id, Persona.default_filters).where(Persona.model_id.in_(ids))
    )
    restricted |= {model_id for model_id, filters in personas.all() if filters}
    return restricted


async def withheld_field_ids(db, model_ids: Iterable[UUID]) -> set[UUID]:
    """Dimension and measure ids whose values are withheld from AI payloads."""
    ids = list(model_ids)
    if not ids:
        return set()
    restricted = await row_restricted_model_ids(db, ids)
    withheld = await tagged_field_ids(db, ids)
    if restricted:
        every = select(Dimension.id).where(Dimension.model_id.in_(list(restricted))).union(
            select(Measure.id).where(Measure.model_id.in_(list(restricted)))
        )
        withheld |= set((await db.execute(every)).scalars().all())
    return withheld


async def tagged_field_ids(db, model_ids: Iterable[UUID]) -> set[UUID]:
    """Dimension and measure ids whose source column carries a data tag."""
    ids = list(model_ids)
    if not ids:
        return set()
    tagged = tagged_columns_select(ids)
    dimensions = select(Dimension.id).where(
        Dimension.model_id.in_(ids),
        Dimension.source_column_id.in_(tagged),
    )
    measures = select(Measure.id).where(
        Measure.model_id.in_(ids), Measure.source_column_id.in_(tagged),
    )
    return set((await db.execute(dimensions.union(measures))).scalars().all())


async def result_values_may_reach_ai(
    db, bound_source_columns: Iterable[dict[str, str]] | None,
) -> bool:
    """Allow result values only with pinned physical lineage and no live tag.

    The query router supplies the physical IDs from the executed deployed
    snapshot. Draft Dimension/Measure rows cannot change this decision.
    """
    if not bound_source_columns:
        return False
    try:
        bound = {
            (UUID(str(item["model_id"])), UUID(str(item["column_id"])))
            for item in bound_source_columns
        }
    except (TypeError, ValueError, KeyError, AttributeError):
        return False
    if not bound:
        return False
    model_ids = {model_id for model_id, _column_id in bound}
    column_ids = {column_id for _model_id, column_id in bound}
    known_query = (
        select(ModelTable.model_id, ModelColumn.id)
        .join(ModelColumn, ModelColumn.model_table_id == ModelTable.id)
        .where(ModelTable.model_id.in_(model_ids), ModelColumn.id.in_(column_ids))
    )
    known = set((await db.execute(known_query)).all())
    if not bound.issubset(known):
        return False
    return not bool(column_ids & await tagged_column_ids(db, model_ids))
