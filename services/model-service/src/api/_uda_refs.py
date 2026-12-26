"""Shared reference guard for deleting a single user-defined attribute.

Both UI-reachable single-UDA delete endpoints route through this guard:

  - ``table_attributes.py::delete_table_attribute`` (kind=user_defined) — the
    path the frontend AttributesTab Delete button calls.
  - ``user_defined_attributes.py::delete_user_defined_attribute`` — the direct
    REST endpoint.

Before this guard existed both endpoints checked only ``Dimension`` and
``Measure`` references. A generated UDA that keys a ``HierarchyLevel`` (or is
attached as a ``HierarchyLevelAttribute``) could therefore be hard-deleted from
the table editor, leaving a dangling ``key_attribute_id`` — the same data-loss
class as F-016-07, but on the per-attribute delete path (Bug-1505, F-016-08).

The hierarchy-level / level-attribute reference check here mirrors the
surviving-reference scan in ``hierarchies.py::_delete_unreferenced_generated_udas``
so that a UDA referenced by ANY hierarchy level cannot be deleted via EITHER
endpoint.
"""
from __future__ import annotations

from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import or_, select

from shared.db.models import (
    Dimension,
    HierarchyDefinition,
    HierarchyLevel,
    HierarchyLevelAttribute,
    Join,
    Measure,
    ModelColumn,
    ModelTable,
    UserDefinedAttribute,
)
from shared.semantic.join_population_validator import _join_labels
from shared.semantic.join_predicate import compound_join_references
from shared.semantic.uda_expansion import referenced_uda_names


async def uda_dependents(db, *, table_id: UUID, name: str, exclude_id: UUID) -> list[str]:
    """Names of the other UDAs of the table whose expression uses ``name``.

    Bug-10639: a UDA may use another UDA of its table by name. A name resolves
    to a physical column first, so only names that are not physical columns
    are references (the same rule as ``shared.semantic.uda_expansion``).
    """
    siblings = (
        await db.execute(
            select(UserDefinedAttribute).where(UserDefinedAttribute.table_id == table_id)
        )
    ).scalars().all()
    physical = {
        str(c).lower()
        for c in (
            await db.execute(
                select(ModelColumn.column_name).where(ModelColumn.model_table_id == table_id)
            )
        ).scalars().all()
    }
    target = (name or "").lower()
    out: list[str] = []
    for sibling in siblings:
        if sibling.id == exclude_id or not sibling.expression:
            continue
        try:
            names = referenced_uda_names(sibling.expression, physical)
        except Exception:
            continue
        if target in names:
            out.append(sibling.name)
    return sorted(out)


async def assert_uda_not_default_date(db, *, model_id: UUID, attribute_id: UUID) -> None:
    """Raise 409 when a measure uses the attribute as its default date dimension.

    Called before the attribute stops being a date: the measures that order
    and total by it would be left with a date that is no longer one.
    """
    names = sorted((await db.execute(
        select(Measure.name).where(
            Measure.model_id == model_id,
            Measure.date_dimension_uda_id == attribute_id,
        )
    )).scalars().all())
    if names:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "Cannot change the type of this attribute: it is the Default "
                f"date dimension of {', '.join(names)}. Choose another Default "
                "date dimension on those measures first."
            ),
        )


async def assert_uda_deletable(db, *, model_id: UUID, attribute_id: UUID) -> None:
    """Raise 409 if any model object still references the given UDA.

    Checks dimensions, measures, hierarchy-level key attributes, and
    hierarchy-level display/filter attributes. Used by both single-UDA delete
    endpoints so the guard cannot be bypassed from either surface.
    """
    join_refs = await compound_join_uses(db, model_id=model_id, kind="user_defined", attribute_ids={attribute_id})
    dim_result = await db.execute(
        select(Dimension.name).where(
            Dimension.model_id == model_id,
            Dimension.user_defined_attribute_id == attribute_id,
        )
    )
    meas_result = await db.execute(
        select(Measure.name).where(
            Measure.model_id == model_id,
            or_(
                Measure.user_defined_attribute_id == attribute_id,
                # A measure's default date dimension may be this attribute.
                Measure.date_dimension_uda_id == attribute_id,
            ),
        )
    )
    # Hierarchy levels that key on this UDA. Join to the hierarchy/level so the
    # rejection message names the level the modeller would orphan.
    level_key_result = await db.execute(
        select(HierarchyDefinition.name, HierarchyLevel.name)
        .join(HierarchyLevel, HierarchyLevel.hierarchy_id == HierarchyDefinition.id)
        .where(
            HierarchyDefinition.model_id == model_id,
            HierarchyLevel.key_attribute_source == "user_defined_attribute",
            HierarchyLevel.key_attribute_id == attribute_id,
        )
    )
    # Hierarchy levels that carry this UDA as a display/filter attribute.
    level_attr_result = await db.execute(
        select(HierarchyDefinition.name, HierarchyLevel.name)
        .join(HierarchyLevel, HierarchyLevel.hierarchy_id == HierarchyDefinition.id)
        .join(
            HierarchyLevelAttribute,
            HierarchyLevelAttribute.level_id == HierarchyLevel.id,
        )
        .where(
            HierarchyDefinition.model_id == model_id,
            HierarchyLevelAttribute.attribute_source == "user_defined_attribute",
            HierarchyLevelAttribute.attribute_id == attribute_id,
        )
    )

    dim_refs = [r[0] for r in dim_result.fetchall()]
    meas_refs = [r[0] for r in meas_result.fetchall()]
    level_refs = sorted({f"{h}.{lvl}" for h, lvl in level_key_result.fetchall()})
    level_attr_refs = sorted({f"{h}.{lvl}" for h, lvl in level_attr_result.fetchall()})

    uda_refs: list[str] = []
    if not (dim_refs or meas_refs or level_refs or level_attr_refs or join_refs):
        attribute = await db.get(UserDefinedAttribute, attribute_id)
        if attribute is not None:
            uda_refs = await uda_dependents(
                db, table_id=attribute.table_id, name=attribute.name,
                exclude_id=attribute.id,
            )
        if not uda_refs:
            return

    refs: list[str] = []
    if dim_refs:
        refs.append(f"dimensions: {', '.join(dim_refs)}")
    if meas_refs:
        refs.append(f"measures: {', '.join(meas_refs)}")
    if level_refs:
        refs.append(f"hierarchy levels (key): {', '.join(level_refs)}")
    if level_attr_refs:
        refs.append(f"hierarchy levels (attribute): {', '.join(level_attr_refs)}")
    if uda_refs:
        refs.append(f"calculated attributes: {', '.join(uda_refs)}")
    if join_refs:
        names = await blocking_join_names(db, join_refs)
        refs.append(f"joins: {', '.join(names)}")

    raise HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail=f"Cannot delete attribute; it is referenced by {'; '.join(refs)}",
    )


async def blocking_join_names(db, joins: list[Join]) -> list[str]:
    """Each join named by its tables and columns, as the modeller sees them."""
    if not joins:
        return []
    table_ids = {table_id for join in joins for table_id in (join.left_table_id, join.right_table_id)}
    column_ids = {column_id for join in joins for column_id in (join.left_column_id, join.right_column_id) if column_id is not None}
    tables = {row.id: row for row in (await db.execute(
        select(ModelTable).where(ModelTable.id.in_(table_ids))
    )).scalars().all()}
    columns = {row.id: row for row in (await db.execute(
        select(ModelColumn).where(ModelColumn.id.in_(column_ids))
    )).scalars().all()}
    return sorted(label["join_label"] for label in _join_labels(joins, tables, columns).values())


async def compound_join_uses(db, *, model_id: UUID, kind: str, attribute_ids: set[UUID]) -> list[Join]:
    joins = (await db.execute(select(Join).where(
        Join.model_id == model_id, Join.key_pairs.is_not(None),
    ))).scalars().all()
    return [join for join in joins if any(
        operand.kind == kind and operand.id in attribute_ids for operand in compound_join_references(join)
    )]
