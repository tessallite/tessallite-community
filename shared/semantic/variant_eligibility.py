"""Eligibility of a time comparison in a model's date and hierarchy metadata."""
from __future__ import annotations

from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from shared.db.models import HierarchyDefinition, HierarchyLevel, Join, ModelColumn, ModelTable
from shared.schemas.measure_formats import (
    TIME_VARIANT_REQUIRED_UNIT,
    missing_unit_reason,
    variant_aggregation_error,
)
from shared.semantic.variant_date import (
    SETTING_LABEL,
    date_joins,
    default_date_reference,
    hierarchy_built_on,
    hierarchy_date_source,
    hierarchy_mismatch_message,
    missing_base_date_message,
)


async def load_date_joins(db: Any, model_id: UUID, *, snapshot: dict | None = None) -> list[Any]:
    """The model's joins as the date rule reads them (``date_joins``): a join
    declared on a dimension alias also stands for the table it is an
    occurrence of."""
    if snapshot is not None:
        return date_joins(snapshot.get("joins"), snapshot.get("tables"), snapshot.get("columns"))
    joins = (await db.execute(
        select(Join).where(Join.model_id == model_id)
    )).scalars().all()
    tables = (await db.execute(
        select(ModelTable).where(ModelTable.model_id == model_id)
    )).scalars().all()
    if not any(table.alias_of_table_id is not None for table in tables):
        return list(joins)
    columns = (await db.execute(
        select(ModelColumn).where(
            ModelColumn.model_table_id.in_([table.id for table in tables])
        )
    )).scalars().all()
    return date_joins(joins, tables, columns)


async def variant_date_reason(
    db,
    model_id: UUID,
    *,
    base: Any,
    hierarchy_id: UUID | None,
    variant_name: str | None = None,
    snapshot: dict | None = None,
    hierarchies: dict[str, dict] | None = None,
    joins: list[Any] | None = None,
) -> str | None:
    """The save rule of a time variant's date. None when it holds.

    A variant works from its base measure's default date dimension, so the
    base must have one, and a hierarchy the variant uses must be built on that
    same date (``shared.semantic.variant_date``).
    """
    name = variant_name or f"a time variant of '{base.name}'"
    reference = default_date_reference(base)
    if reference is None:
        if variant_name is None:
            return (
                f"A time variant works from the {SETTING_LABEL} of its base "
                f"measure. Set the {SETTING_LABEL} on '{base.name}' first."
            )
        return missing_base_date_message(name, base.name)
    if hierarchy_id is None:
        return None
    if hierarchies is None:
        hierarchy = await db.get(HierarchyDefinition, hierarchy_id)
        hierarchy_name = hierarchy.name if hierarchy is not None else None
    else:
        hierarchy = hierarchies.get(str(hierarchy_id))
        hierarchy_name = hierarchy["name"] if hierarchy is not None else None
    if hierarchy is None:
        return None
    if joins is None:
        joins = await load_date_joins(db, model_id, snapshot=snapshot)
    if hierarchy_built_on(hierarchy, reference, joins):
        return None
    has_period_date = hierarchy_date_source(hierarchy) is not None
    if variant_name is None:
        if not has_period_date:
            return (
                f"The hierarchy '{hierarchy_name}' declares no period date, so "
                f"it is not built on the {SETTING_LABEL} of '{base.name}'. Set "
                f"the period date of the hierarchy to that date."
            )
        return (
            f"The hierarchy '{hierarchy_name}' is not built on the "
            f"{SETTING_LABEL} of '{base.name}'. Choose a hierarchy built on "
            f"that date, or change the {SETTING_LABEL} of '{base.name}'."
        )
    return hierarchy_mismatch_message(
        name, base.name, hierarchy_name, has_period_date=has_period_date,
    )


async def period_units_on_date(
    db, model_id: UUID, base: Any, *,
    snapshot: dict | None = None, hierarchies: dict[str, dict] | None = None,
    joins: list[Any] | None = None,
) -> set[str]:
    """Declared time units of the levels of every time hierarchy built on the
    base measure's Default date dimension (``hierarchy_built_on``)."""
    reference = default_date_reference(base)
    if reference is None:
        return set()
    if joins is None:
        joins = await load_date_joins(db, model_id, snapshot=snapshot)
    if hierarchies is not None:
        return {
            level["time_unit"] for hierarchy in hierarchies.values()
            if hierarchy.get("dimension_kind") == "time" and hierarchy_built_on(hierarchy, reference, joins)
            for level in hierarchy.get("levels") or [] if level.get("time_unit")
        }
    draft_hierarchies = (await db.execute(
        select(HierarchyDefinition).where(
            HierarchyDefinition.model_id == model_id,
            HierarchyDefinition.dimension_kind == "time",
        )
    )).scalars().all()
    on_date = [h.id for h in draft_hierarchies if hierarchy_built_on(h, reference, joins)]
    if not on_date:
        return set()
    units = (await db.execute(
        select(HierarchyLevel.time_unit).where(HierarchyLevel.hierarchy_id.in_(on_date))
    )).scalars().all()
    return {unit for unit in units if unit}


async def load_variant_hierarchies(db, model_id: UUID) -> dict[str, dict]:
    """Load the hierarchy metadata once for a full model validation."""
    hierarchies = (await db.execute(
        select(HierarchyDefinition)
        .where(HierarchyDefinition.model_id == model_id)
        .options(selectinload(HierarchyDefinition.levels))
    )).scalars().all()
    return {
        str(hierarchy.id): {
            "name": hierarchy.name,
            "dimension_kind": hierarchy.dimension_kind,
            "date_config": hierarchy.date_config,
            "levels": [{"time_unit": level.time_unit} for level in hierarchy.levels],
        }
        for hierarchy in hierarchies
    }


def variant_kind_reason(
    kind: str,
    *,
    measure_name: str,
    units: set[str],
    semi_additive_behavior: str | None = None,
    base_aggregation: str | None = "sum",
) -> str | None:
    """None when the kind is admissible for a base measure that has its
    Default date dimension; otherwise the explanation. The two rules are the
    shared ones: the aggregation (``variant_aggregation_error``, which lists
    the kinds that are allowed) and the reference level's unit."""
    if kind not in TIME_VARIANT_REQUIRED_UNIT:
        return f"Unknown time variant kind '{kind}'. Choose a supported time comparison."
    refusal = variant_aggregation_error(
        measure_name, kind, base_aggregation, semi_additive_behavior,
    )
    if refusal:
        return refusal
    required_unit = TIME_VARIANT_REQUIRED_UNIT[kind]
    if required_unit is not None and required_unit not in units:
        return missing_unit_reason(kind)
    return None


async def variant_eligibility_reason(
    db,
    model_id: UUID,
    *,
    base: Any,
    kind: str,
    hierarchy_id: UUID | None,
    variant_name: str | None,
    hierarchies: dict[str, dict] | None = None,
    joins: list[Any] | None = None,
) -> str | None:
    """Save and revalidation use the same date, hierarchy and kind checks."""
    date_reason = await variant_date_reason(
        db, model_id, base=base, hierarchy_id=hierarchy_id, variant_name=variant_name,
        hierarchies=hierarchies, joins=joins,
    )
    if date_reason:
        return date_reason
    units = (
        await period_units_on_date(db, model_id, base, hierarchies=hierarchies, joins=joins)
        if TIME_VARIANT_REQUIRED_UNIT.get(kind) is not None else set()
    )
    return variant_kind_reason(
        kind, measure_name=base.name, units=units,
        semi_additive_behavior=getattr(base, "semi_additive_behavior", None),
        base_aggregation=getattr(base, "default_agg", None),
    )
