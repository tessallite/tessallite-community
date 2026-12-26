"""Default date dimension of a measure: the one eligibility rule.

A measure's default date dimension is the date a semi-additive behaviour
orders by and totals per, and the calendar anchor of its time variants. It is
stored on the measure as the dimension's backing: a physical column
(``date_dimension_column_id``) or a user-defined attribute
(``date_dimension_uda_id``), never both.

The model service owns which dimensions qualify. The pick list, the save
validation and the model-health check all read ``classify_candidates`` so they
cannot disagree. Date typing comes from ``shared.connector_qualify`` only.
"""
from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, Iterable
from uuid import UUID

from sqlalchemy import select

from src.api._source_types import TABLE_CONNECTOR, effective_column_type
from shared.connector_qualify import is_date_anchor_type
from shared.db.models import (
    Dimension,
    FactGroup,
    FactGroupTableBinding,
    HierarchyDefinition,
    Join,
    Measure,
    ModelColumn,
    ModelTable,
    UserDefinedAttribute,
)
from shared.schemas.measure_formats import variant_aggregation_error
from shared.schemas.measure_kinds import is_calculated, is_time_variant
from shared.semantic.model_validator import _load_model_structure, calculated_variant_error
from shared.semantic.model_table_alias import ModelTableAliasError, resolve_selected_table_occurrences
from shared.semantic.variant_date import (
    OTHER_FACT_DATE,
    SETTING_LABEL,
    default_date_reference,
    hierarchy_date_source,
    is_other_fact_date_table,
    same_date,
    variant_base_error,
)
from shared.semantic.variant_eligibility import (
    load_date_joins,
    load_variant_hierarchies,
    variant_date_reason,
    variant_eligibility_reason,
)

# Why a dimension is not offered. The drawer turns each code into guidance.
REASON_NOT_DATE_TYPE = "not_date_type"
REASON_NOT_JOINED = "not_joined"
REASON_NO_BACKING = "no_typed_backing"
REASON_OTHER_FACT = "other_fact_table"


@dataclass(frozen=True)
class Candidate:
    """One model dimension judged against the eligibility rule."""

    dimension_id: UUID
    dimension_name: str
    display_name: str
    kind: str | None  # "column" | "uda" | None when the dimension has neither
    column_id: UUID | None
    uda_id: UUID | None
    table_id: UUID | None
    table_name: str | None
    data_type: str | None
    reason: str | None  # None when eligible

    @property
    def eligible(self) -> bool:
        return self.reason is None


def joined_table_ids(start: UUID | None, joins: Iterable[Any]) -> set[UUID]:
    """Tables reachable from *start* over the model's joins, *start* included."""
    if start is None:
        return set()
    adjacency: dict[UUID, set[UUID]] = {}
    for join in joins:
        adjacency.setdefault(join.left_table_id, set()).add(join.right_table_id)
        adjacency.setdefault(join.right_table_id, set()).add(join.left_table_id)
    seen = {start}
    frontier = [start]
    while frontier:
        for neighbour in adjacency.get(frontier.pop(), ()):
            if neighbour not in seen:
                seen.add(neighbour)
                frontier.append(neighbour)
    return seen


def judge_backing(
    *, data_type: str | None, table_id: UUID | None, reachable: set[UUID] | None,
    other_fact_ids: set[UUID],
) -> str | None:
    """The eligibility predicate. Returns None when eligible, else a reason code.

    *reachable* is None for a measure with no table of its own (a calculated or
    composite measure): any date dimension of the model then qualifies.
    """
    if not is_date_anchor_type(data_type):
        return REASON_NOT_DATE_TYPE
    if table_id in other_fact_ids:
        return REASON_OTHER_FACT
    if reachable is not None and table_id not in reachable:
        return REASON_NOT_JOINED
    return None


async def measure_table_id(
    db, *, source_column_id: UUID | None, user_defined_attribute_id: UUID | None,
) -> UUID | None:
    """The table a measure aggregates, from its column or its attribute."""
    if source_column_id is not None:
        column = await db.get(ModelColumn, source_column_id)
        if column is not None:
            return column.model_table_id
    if user_defined_attribute_id is not None:
        attribute = await db.get(UserDefinedAttribute, user_defined_attribute_id)
        if attribute is not None:
            return attribute.table_id
    return None


async def _canonical_reachable_tables(
    db, tables: dict[UUID, ModelTable], selected: set[UUID], reachable: set[UUID],
) -> set[UUID]:
    """Keep valid joined aliases and expose inherited dates only for a unique role."""
    families: dict[UUID, set[UUID]] = {}
    for table_id in selected:
        table = tables.get(table_id)
        if table is not None and table.alias_of_table_id is not None:
            families.setdefault(table.alias_of_table_id, set()).add(table_id)
    if not families:
        return reachable

    # Inheritance requires the complete column set, including non-date keys.
    alias_ids = set().union(*families.values())
    family_ids = (set(families) | alias_ids) & tables.keys()
    columns = (await db.execute(
        select(ModelColumn).where(ModelColumn.model_table_id.in_(family_ids))
    )).scalars().all()
    by_table: dict[UUID, dict[UUID, ModelColumn]] = {}
    for column in columns:
        by_table.setdefault(column.model_table_id, {})[column.id] = column

    # A joined original owns its dates directly, even alongside other roles.
    eligible = reachable - alias_ids
    for parent, aliases in families.items():
        if parent not in tables:
            continue
        # A second selected role makes inheritance ambiguous even if it
        # lacks a join. Each qualified role still stands on its own.
        unique = parent not in selected and len(aliases) == 1
        for alias in aliases & reachable:
            try:
                _, occurrences = resolve_selected_table_occurrences(
                    {parent: tables[parent], alias: tables[alias]},
                    by_table.get(parent, {}) | by_table.get(alias, {}),
                    {alias},
                )
            except ModelTableAliasError:
                continue
            eligible.add(occurrences[parent].id)
            if unique:
                eligible.add(parent)
    return eligible


async def classify_candidates(
    db, model_id: UUID, *, measure_table: UUID | None,
) -> list[Candidate]:
    """Judge every dimension of the model as a default date for one measure."""
    dimensions = list((await db.execute(
        select(Dimension).where(Dimension.model_id == model_id).order_by(Dimension.name)
    )).scalars().all())
    tables = {
        t.id: t for t in (await db.execute(
            select(ModelTable).options(TABLE_CONNECTOR).where(ModelTable.model_id == model_id)
        )).scalars().all()
    }
    column_ids = {d.source_column_id for d in dimensions if d.source_column_id}
    uda_ids = {
        d.user_defined_attribute_id for d in dimensions if d.user_defined_attribute_id
    }
    columns = {
        c.id: c for c in (await db.execute(
            select(ModelColumn).where(ModelColumn.id.in_(column_ids))
        )).scalars().all()
    } if column_ids else {}
    attributes = {
        u.id: u for u in (await db.execute(
            select(UserDefinedAttribute).where(UserDefinedAttribute.id.in_(uda_ids))
        )).scalars().all()
    } if uda_ids else {}
    reachable: set[UUID] | None = None
    other_fact_ids: set[UUID] = set()
    if measure_table is not None:
        other_fact_ids = {
            table.id for table in tables.values()
            if is_other_fact_date_table(measure_table, table)
        }
        group_ids = (
            select(FactGroupTableBinding.fact_group_id)
            .join(FactGroup, FactGroup.id == FactGroupTableBinding.fact_group_id)
            .where(
                FactGroup.model_id == model_id,
                FactGroupTableBinding.model_table_id == measure_table,
            )
        )
        group_tables = set((await db.execute(
            select(FactGroupTableBinding.model_table_id).where(
                FactGroupTableBinding.fact_group_id.in_(group_ids),
            )
        )).scalars().all())
        # In an unfinished draft the fact may not have a group yet. Even
        # there, a path through another fact cannot prove a date for this one.
        allowed = (group_tables or set(tables)) - other_fact_ids
        joins = (await db.execute(
            select(Join).where(
                Join.model_id == model_id,
                Join.left_table_id.in_(allowed),
                Join.right_table_id.in_(allowed),
            )
        )).scalars().all()
        reachable = joined_table_ids(measure_table, joins)
        if group_tables:
            reachable = await _canonical_reachable_tables(db, tables, allowed, reachable)

    out: list[Candidate] = []
    for dim in dimensions:
        column = columns.get(dim.source_column_id) if dim.source_column_id else None
        attribute = (
            attributes.get(dim.user_defined_attribute_id)
            if dim.user_defined_attribute_id else None
        )
        if column is not None:
            kind, table_id = "column", column.model_table_id
            data_type = effective_column_type(tables[table_id], column) if table_id in tables else None
        elif attribute is not None:
            kind, table_id, data_type = "uda", attribute.table_id, attribute.output_data_type
        else:
            kind, table_id, data_type = None, None, None
        reason = (
            REASON_NO_BACKING if kind is None
            else judge_backing(
                data_type=data_type, table_id=table_id, reachable=reachable,
                other_fact_ids=other_fact_ids,
            )
        )
        table = tables.get(table_id) if table_id else None
        out.append(Candidate(
            dimension_id=dim.id,
            dimension_name=dim.name,
            display_name=dim.display_name or dim.name,
            kind=kind,
            column_id=column.id if column is not None else None,
            uda_id=attribute.id if (column is None and attribute is not None) else None,
            table_id=table_id,
            table_name=(table.alias or table.display_name) if table is not None else None,
            data_type=data_type,
            reason=reason,
        ))
    return out


_REASON_TEXT = {
    REASON_NOT_DATE_TYPE: (
        "it is not a date or timestamp. Create a user-defined attribute of type "
        "date that converts it, add it as a dimension, and choose that dimension"
    ),
    REASON_NOT_JOINED: (
        "its table is not joined to the measure's table within its fact group. "
        "Join a date dimension in that group, or choose a date on the measure's own table"
    ),
    REASON_OTHER_FACT: OTHER_FACT_DATE,
    REASON_NO_BACKING: (
        "it has no typed source. Create a user-defined attribute of type date, "
        "add it as a dimension, and choose that dimension"
    ),
}


async def validate_default_date(
    db,
    model_id: UUID,
    *,
    measure_name: str,
    measure_table: UUID | None,
    column_id: UUID | None,
    uda_id: UUID | None,
) -> str | None:
    """Check a chosen default date against the eligibility rule.

    Returns None when the choice is valid (or nothing is chosen), else the
    message to show the modeller.
    """
    if column_id is None and uda_id is None:
        return None
    if column_id is not None and uda_id is not None:
        return (
            f"Measure '{measure_name}': the {SETTING_LABEL} is either a column "
            "or a user-defined attribute, not both."
        )
    candidates = await classify_candidates(db, model_id, measure_table=measure_table)
    matches = [
        c for c in candidates
        if (column_id is not None and c.column_id == column_id)
        or (uda_id is not None and c.uda_id == uda_id)
    ]
    if not matches:
        return (
            f"Measure '{measure_name}': the {SETTING_LABEL} must be one of the "
            "model's date dimensions. Add the date as a dimension first."
        )
    if any(c.eligible for c in matches):
        return None
    worst = matches[0]
    return (
        f"Measure '{measure_name}': dimension '{worst.dimension_name}' cannot be "
        f"the {SETTING_LABEL} because {_REASON_TEXT[worst.reason]}."
    )


async def default_date_findings(db, model_id: UUID) -> list[tuple[UUID, str, str]]:
    """Model-health check: ``(measure id, measure name, reason)`` per problem.

    Lists every base measure that has a semi-additive behaviour and no default
    date dimension, and every base measure whose stored default date no longer
    passes the eligibility rule (retyped, unjoined, or no longer a dimension).
    A time variant works from its base measure's date: it is listed when it
    cannot be calculated over that date (``variant_date_findings``).
    """
    measures = (await db.execute(
        select(Measure)
        .where(Measure.model_id == model_id, Measure.variant_kind.is_(None))
        .order_by(Measure.name)
    )).scalars().all()
    findings: list[tuple[UUID, str, str]] = []
    for measure in measures:
        column_id = measure.date_dimension_column_id
        uda_id = measure.date_dimension_uda_id
        if column_id is None and uda_id is None:
            if measure.semi_additive_behavior:
                findings.append((
                    measure.id, measure.name,
                    f"Measure '{measure.name}' uses the semi-additive behaviour "
                    f"'{measure.semi_additive_behavior}' and has no "
                    f"{SETTING_LABEL}. Queries that use it are refused until one "
                    "is chosen.",
                ))
            continue
        reason = await validate_default_date(
            db, model_id,
            measure_name=measure.name,
            measure_table=await measure_table_id(
                db, source_column_id=measure.source_column_id,
                user_defined_attribute_id=measure.user_defined_attribute_id,
            ),
            column_id=column_id,
            uda_id=uda_id,
        )
        if reason:
            findings.append((measure.id, measure.name, reason))
    findings.extend(await variant_date_findings(db, model_id))
    return findings


async def variant_date_findings(db, model_id: UUID) -> list[tuple[UUID, str, str]]:
    """Model-health check for time variants: ``(id, name, reason)`` per problem.

    Lists every variant that cannot give a number, by the same rules the save
    check applies: its base measure is calculated or composite; its base
    measure has no default date dimension; its base
    measure's aggregation does not allow the kind (a trailing sum on an
    average); or no time hierarchy built on the base's date has a level of the
    unit the kind refers to. A report takes the variant's periods from the
    hierarchy it uses, so the hierarchy stored on the variant row is not
    judged here; revalidation marks a stored hierarchy on another date invalid.
    """
    measures = (await db.execute(
        select(Measure).where(Measure.model_id == model_id).order_by(Measure.name)
    )).scalars().all()
    by_id = {measure.id: measure for measure in measures}
    variants = [measure for measure in measures if is_time_variant(measure)]
    if not variants:
        return []
    hierarchies = await load_variant_hierarchies(db, model_id)
    joins = await load_date_joins(db, model_id)
    findings: list[tuple[UUID, str, str]] = []
    structure = None
    for variant in variants:
        base = by_id.get(variant.variant_of_measure_id)
        if base is None:
            continue
        reason = variant_base_error(variant.name, base)
        if reason is None and is_calculated(base):
            if structure is None:
                structure = await _load_model_structure(model_id, db)
            reason = calculated_variant_error(base, structure, variant.variant_kind)
        if reason is None:
            reason = await variant_eligibility_reason(
                db, model_id, base=base, kind=variant.variant_kind,
                hierarchy_id=None, variant_name=variant.name,
                hierarchies=hierarchies, joins=joins,
            )
        if reason:
            if reason == variant_aggregation_error(
                base.name, variant.variant_kind, base.default_agg, base.semi_additive_behavior,
            ):
                reason += (
                    f" To fix it, delete '{variant.name}' and add one of the allowed time "
                    f"comparisons to '{base.name}'."
                )
            findings.append((
                variant.id, variant.name,
                reason + " Queries that use it are refused until this is fixed.",
            ))
    return findings


async def date_change_warning(
    db,
    model_id: UUID,
    *,
    base: Measure,
    new_column_id: UUID | None,
    new_uda_id: UUID | None,
    base_updates: dict,
) -> dict | None:
    """What a change of a base measure's default date does to its time variants.

    Clearing or changing the date is accepted. When the measure has time
    variants that work from the date today, the modeller confirms this warning
    first: it names the variants and says what happens to each. ``None`` when
    there is nothing to confirm (no date before, or no variants).

    Returns ``{"message": str, "variants": [{"name", "effect"}]}``. Effects:
    ``refused_until_date_set`` (the date is cleared), ``refused_until_hierarchy_rebuilt``
    (no hierarchy on the new date has the period level the kind needs),
    ``refused_until_base_compatible`` (an edited aggregation disallows the variant),
    ``hierarchy_selection_on_old_date`` (the new date supports the variant, but
    the hierarchy stored on its row is not built on it; a variant's hierarchy
    cannot be edited, so revalidation marks it invalid and publication refuses
    it until the variant is added again), ``moves_to_new_date`` (the variant
    keeps working, over the new date). Model health lists the refused ones
    until they are repaired.
    """
    old_reference = default_date_reference(base)
    if old_reference is None:
        return None
    variants = (await db.execute(
        select(Measure)
        .where(Measure.variant_of_measure_id == base.id)
        .order_by(Measure.name)
    )).scalars().all()
    if not variants:
        return None
    if new_column_id is None and new_uda_id is None:
        affected = [
            {"name": variant.name, "effect": "refused_until_date_set"}
            for variant in variants
        ]
        names = ", ".join(f"'{variant.name}'" for variant in variants)
        return {
            "variants": affected,
            "message": (
                f"Clearing the {SETTING_LABEL} of '{base.name}' takes the date "
                f"away from its time variants: {names}. Queries that use them "
                f"will be refused until a {SETTING_LABEL} is set again. "
                "The change reaches reports when the model is deployed."
            ),
        }
    prospective = SimpleNamespace(
        name=base_updates.get("name", base.name),
        default_agg=base_updates.get("default_agg", base.default_agg),
        semi_additive_behavior=base_updates.get("semi_additive_behavior", base.semi_additive_behavior),
        date_dimension_column_id=new_column_id,
        date_dimension_uda_id=new_uda_id,
    )
    joins = await load_date_joins(db, model_id)
    hierarchies = await load_variant_hierarchies(db, model_id)
    refused: list[str] = []
    moved: list[str] = []
    affected = []
    for variant in variants:
        # What the new date supports, as a report sees it: the report's own
        # hierarchy supplies the periods, not the one stored on the variant.
        reason = await variant_eligibility_reason(
            db, model_id, base=prospective, kind=variant.variant_kind,
            hierarchy_id=None, variant_name=variant.name,
            hierarchies=hierarchies, joins=joins,
        )
        stale = variant.hierarchy_id is not None and await variant_date_reason(
            db, model_id, base=prospective, hierarchy_id=variant.hierarchy_id,
            variant_name=variant.name, hierarchies=hierarchies, joins=joins,
        )
        replace = (
            f" The hierarchy stored on '{variant.name}', "
            f"'{hierarchies[str(variant.hierarchy_id)]['name']}', is not built on "
            f"the new date, so '{variant.name}' is marked invalid and the model cannot be "
            f"deployed until it is replaced: delete '{variant.name}' and add it "
            "again without a hierarchy or with one built on the new date."
        ) if stale else ""
        if reason:
            refused.append(f"'{variant.name}' will be refused after the change. {reason}{replace}")
            aggregation_error = variant_aggregation_error(
                prospective.name, variant.variant_kind,
                prospective.default_agg, prospective.semi_additive_behavior,
            )
            affected.append({
                "name": variant.name,
                "effect": (
                    "refused_until_base_compatible" if reason == aggregation_error
                    else "refused_until_hierarchy_rebuilt"
                ),
            })
        elif stale:
            refused.append(
                f"'{variant.name}' has the period levels it needs on the new date."
                f"{replace} Reports then take its periods from the hierarchy they use."
            )
            affected.append({"name": variant.name, "effect": "hierarchy_selection_on_old_date"})
        else:
            moved.append(f"'{variant.name}'")
            affected.append({"name": variant.name, "effect": "moves_to_new_date"})
    parts = [
        f"Changing the {SETTING_LABEL} of '{base.name}' changes the date its "
        "time variants work from."
    ]
    if moved:
        parts.append(
            f"These will be calculated over the new date: {', '.join(moved)}."
        )
    parts.extend(refused)
    parts.append("The change reaches reports when the model is deployed.")
    return {"variants": affected, "message": " ".join(parts)}


async def hierarchy_date_change_warning(
    db, model_id: UUID, *, hierarchy: HierarchyDefinition, new_date_config,
) -> dict | None:
    """What a change of a hierarchy's period date does to time variants.

    A time variant takes its periods from every time hierarchy built on its
    base measure's default date dimension. Moving a hierarchy to another date
    takes its levels away from the variants of every measure whose date it was
    built on. The change is accepted; the modeller confirms this warning
    first. ``None`` when no variant is affected.

    Returns ``{"message": str, "variants": [{"name", "effect"}]}`` with the
    effect ``loses_hierarchy_levels``. Model health lists a variant that is
    left without a level it needs.
    """
    old_source = hierarchy_date_source(hierarchy)
    if old_source is None:
        return None
    new_source = hierarchy_date_source({"date_config": new_date_config})
    measures = (await db.execute(
        select(Measure).where(Measure.model_id == model_id).order_by(Measure.name)
    )).scalars().all()
    by_id = {measure.id: measure for measure in measures}
    joins = await load_date_joins(db, model_id)
    affected: list[str] = []
    for measure in measures:
        if not is_time_variant(measure):
            continue
        base = by_id.get(measure.variant_of_measure_id)
        reference = default_date_reference(base) if base is not None else None
        if (
            reference is not None
            and same_date(old_source, reference, joins)
            and not same_date(new_source, reference, joins)
        ):
            affected.append(measure.name)
    if not affected:
        return None
    names = ", ".join(f"'{name}'" for name in affected)
    return {
        "variants": [
            {"name": name, "effect": "loses_hierarchy_levels"} for name in affected
        ],
        "message": (
            f"Changing the period date of the hierarchy '{hierarchy.name}' "
            f"takes its levels away from these time variants, which work from "
            f"the date it is built on today: {names}. A report that shows them "
            f"by the levels of '{hierarchy.name}' will be refused with a "
            f"message, and Model Health lists every variant left without a "
            f"level it needs. To keep them, leave the period date as it is, or "
            f"set the {SETTING_LABEL} of their base measures to the new date."
        ),
    }
