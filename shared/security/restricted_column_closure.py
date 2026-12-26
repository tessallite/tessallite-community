"""Column-security inputs and closure used to prepare the persona's model."""
from __future__ import annotations

from typing import Any, Iterable, Mapping
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db.models import PersonaTagRestriction, data_tag_columns
from shared.schemas.measure_kinds import is_calculated
from shared.semantic.calculated_expression import ExpressionValidationError, parse_expression


def _restricted_columns(*columns):
    return (
        select(*columns, data_tag_columns.c.model_column_id)
        .select_from(data_tag_columns)
        .join(PersonaTagRestriction, PersonaTagRestriction.data_tag_id == data_tag_columns.c.tag_id)
    )


async def restricted_column_ids(db: AsyncSession, persona_id: UUID) -> set[UUID]:
    rows = await db.execute(
        _restricted_columns().where(PersonaTagRestriction.persona_id == persona_id)
    )
    return set(rows.scalars().all())


async def restricted_columns_by_persona(
    db: AsyncSession, persona_ids: Iterable[UUID],
) -> dict[UUID, set[UUID]]:
    """Read the live column restrictions for a batch of personas."""
    ids = list(persona_ids)
    if not ids:
        return {}
    rows = await db.execute(
        _restricted_columns(PersonaTagRestriction.persona_id)
        .where(PersonaTagRestriction.persona_id.in_(ids))
    )
    restrictions: dict[UUID, set[UUID]] = {}
    for persona_id, column_id in rows.all():
        restrictions.setdefault(persona_id, set()).add(column_id)
    return restrictions


class ScopedColumns:
    """Column availability over a complete deployed or authoring model.

    A calculation reads through the model's own measures and physical
    columns. Persona allow-lists are applied to the resulting field surface
    independently of those dependencies.
    """

    def __init__(
        self,
        withheld_columns: Iterable[UUID | str],
        model_measures: Iterable[Any],
        *,
        calculated_field_columns: Mapping[str, Iterable[str]],
        columns: Iterable[Mapping[str, Any]],
    ) -> None:
        self.withheld = frozenset(str(column_id) for column_id in withheld_columns)
        measures = list(model_measures)
        self.measures_by_name = {measure.name: measure for measure in measures}
        self.measures_by_id = {str(measure.id): measure for measure in measures}
        self.calculated_field_columns = {
            attribute_id: frozenset(str(column_id) for column_id in column_ids)
            for attribute_id, column_ids in calculated_field_columns.items()
        }
        self.columns = list(columns)

    def allows_attribute(self, attribute_id: str) -> bool:
        reads = self.calculated_field_columns.get(attribute_id)
        return reads is not None and self.withheld.isdisjoint(reads)

    def allows(self, field: Any) -> bool:
        if not self.withheld:
            return True
        pending = [field]
        seen: set[int] = set()
        while pending:
            current = pending.pop()
            key = id(current)
            if key in seen:
                continue
            seen.add(key)
            if str(getattr(current, "source_column_id", None)) in self.withheld:
                return False
            attribute_id = getattr(current, "user_defined_attribute_id", None)
            if attribute_id is not None and not self.allows_attribute(str(attribute_id)):
                return False
            if getattr(current, "calc_expression", None):
                if _calculated_dimension_columns(current, self.columns) & self.withheld:
                    return False
            base_id = getattr(current, "variant_of_measure_id", None)
            if base_id is not None:
                base = self.measures_by_id.get(str(base_id))
                if base is None:
                    return False
                pending.append(base)
            if is_calculated(current):
                try:
                    parsed = parse_expression(getattr(current, "expression", None) or "")
                except ExpressionValidationError:
                    return False
                for reference in parsed.references:
                    if reference.name == "__row_count":
                        continue
                    target = self.measures_by_name.get(reference.name)
                    if target is None:
                        return False
                    pending.append(target)
        return True


def _calculated_dimension_columns(
    dimension: Any, columns: list[Mapping[str, Any]],
) -> set[str]:
    """Ids of the columns a calculated dimension's expression names in its
    tables, matched by name the way the rewriter qualifies them. An expression
    that does not parse reads every column of its tables (fails closed)."""
    import sqlglot
    from sqlglot import exp

    tables = {str(t) for t in (getattr(dimension, "calc_expression_tables", None) or [])}
    in_tables = [c for c in columns if str(c.get("model_table_id")) in tables]
    try:
        tree = sqlglot.parse_one(dimension.calc_expression, read="postgres")
    except sqlglot.errors.ParseError:
        return {str(c.get("id")) for c in in_tables}
    names = {node.name.lower() for node in tree.find_all(exp.Column)}
    return {
        str(c.get("id")) for c in in_tables
        if str(c.get("column_name") or "").lower() in names
    }
