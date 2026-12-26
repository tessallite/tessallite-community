"""Measure-versus-dimension warnings for a model's fact tables.

One implementation for the validation endpoint and the Model Health re-check:
which measures look like keys or attributes by declared type, declared keys
and cardinality (``shared.semantic.table_analyzer.validate_measures``).
"""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from uuid import UUID

from sqlglot import exp
from sqlglot.errors import ParseError, TokenError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from shared.db.models import Measure, ModelColumn, ModelTable, UserDefinedAttribute
from shared.schemas.pydantic_models import MeasureWarningResponse
from shared.semantic.expression_functions import parse_scalar_expression
from shared.semantic.graph_order import FACT_TABLE_TYPE
from shared.semantic.table_analyzer import validate_measures
from shared.semantic.uda_expansion import (
    UdaPhysicalColumns, expand_uda_expression, normalize_uda_expression_quoting,
)


def _attribute_value_column(
    attribute: UserDefinedAttribute, siblings: Sequence[UserDefinedAttribute], table: ModelTable,
) -> ModelColumn | None:
    """Identify a column that the attribute projects as its whole value."""
    try:
        expanded = expand_uda_expression(attribute, siblings, table.columns, owner_table=table)
        value = parse_scalar_expression(
            normalize_uda_expression_quoting(expanded), nothing_else=True,
        ).unnest()
        if isinstance(value, exp.Column):
            return UdaPhysicalColumns(table.columns).resolve(value)
    except (ParseError, TokenError, ValueError):
        # Model validation already reports invalid expressions. They do not
        # establish that a physical column is being aggregated.
        return None
    return None


async def measure_role_warnings(
    db: AsyncSession, model_id: UUID
) -> list[MeasureWarningResponse]:
    """Return the warnings for the measures placed on the model's fact tables.

    Include attribute-backed measures that directly represent a physical column.
    """
    from src.api.tables import declared_join_key_column_ids

    tables_result = await db.execute(
        select(ModelTable)
        .where(ModelTable.model_id == model_id, ModelTable.table_type == FACT_TABLE_TYPE)
        .options(selectinload(ModelTable.columns))
    )
    fact_tables = {t.id: t for t in tables_result.scalars().all()}

    measures_result = await db.execute(
        select(Measure).where(Measure.model_id == model_id)
    )
    measures = list(measures_result.scalars().all())
    source_col_ids = {m.source_column_id for m in measures if m.source_column_id}
    attribute_ids = {
        m.user_defined_attribute_id for m in measures if getattr(m, "user_defined_attribute_id", None)
    }
    if attribute_ids and fact_tables:
        result = await db.execute(
            select(UserDefinedAttribute).where(
                UserDefinedAttribute.model_id == model_id,
                UserDefinedAttribute.table_id.in_(fact_tables),
            )
        )
        attributes_by_table: dict[UUID, list[UserDefinedAttribute]] = defaultdict(list)
        for attribute in result.scalars().all():
            attributes_by_table[attribute.table_id].append(attribute)
        for table_id, attributes in attributes_by_table.items():
            for attribute in attributes:
                if attribute.id in attribute_ids:
                    column = _attribute_value_column(attribute, attributes, fact_tables[table_id])
                    if column is not None:
                        source_col_ids.add(column.id)

    columns_by_table: dict[UUID, set[str]] = {}
    for table_id, table in fact_tables.items():
        ids = {str(column.id) for column in table.columns if column.id in source_col_ids}
        if ids:
            columns_by_table[table_id] = ids

    join_key_ids = (
        await declared_join_key_column_ids(db, model_id) if columns_by_table else set()
    )
    warnings: list[MeasureWarningResponse] = []
    for table_id, column_ids in columns_by_table.items():
        for w in validate_measures(fact_tables[table_id], column_ids, join_key_ids):
            warnings.append(MeasureWarningResponse(
                column_id=w.column_id, column_name=w.column_name,
                current_role=w.current_role, suggested_role=w.suggested_role,
                severity=w.severity, reason=w.reason,
            ))
    return warnings
