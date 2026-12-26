"""Bounded, read-only sample values for a proposed calculated or composite measure.

The modeller sees one value before saving. The sample runs only on the
project's own registered sources, through the shared source executor, on the
same modeller gate as expression validation (constitution rule 3.12). It
writes nothing and applies no persona, CLS or RLS.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlglot import exp

from shared.db.models import DataSource, Measure, ModelTable, UserDefinedAttribute
from shared.recipes.numeric_expression import (
    numeric_constant,
    round_precision,
    validate_numeric_expression,
)
from shared.recipes.schema import SemanticProgramReferenceError, resolve_semantic_program_references
from shared.schemas.measure_kinds import (
    CALCULATION_AS_WRITTEN,
    is_calculated,
    is_composite,
    is_time_variant,
)
from shared.semantic.calculated_columns import render_calculated_with_operand
from shared.semantic.calculated_expression import ExpressionValidationError, parse_expression
from shared.semantic.expression_functions import parse_scalar_expression
from shared.semantic.model_validator import _load_model_structure, calculated_leaf_measures
from shared.semantic.pg_numeric import calculate_numeric, numeric_checked, numeric_to_decimal
from shared.semantic.uda_expansion import expand_uda_expression
from shared.semantic.uda_validation import probe_uda_expression
from src.api._scope import resolve_source_connection


class MeasureSampleError(ValueError):
    """The proposed measure cannot be sampled from the model's sources."""


def _leaf_table_id(leaf: Any, structure: Any) -> Any:
    column = structure.columns.get(getattr(leaf, "source_column_id", None))
    if column is not None:
        return getattr(column, "model_table_id", None)
    attribute = structure.attributes.get(getattr(leaf, "user_defined_attribute_id", None))
    if attribute is not None:
        return getattr(attribute, "table_id", None)
    return None


async def _sample_probe(
    db,
    *,
    project_id: UUID,
    current_user: Any,
    table: ModelTable,
    column_types: dict[str, str],
    expression_sql: str,
) -> tuple[str | None, str | None]:
    source = await db.get(DataSource, table.source_id) if getattr(table, "source_id", None) else None
    if source is None or source.model_id != table.model_id:
        return None, "Source not found for this table."
    try:
        connection = await resolve_source_connection(
            db, source, expected_project_id=project_id,
        )
    except Exception as exc:
        detail = getattr(exc, "detail", None) or str(exc)
        return None, str(detail)
    proof = await probe_uda_expression(
        db, physical_name=table.physical_name, connection=connection,
        expression=expression_sql, referenced_column_types=column_types,
        tenant_slug=current_user.tenant_id, sample=True,
        expected_output_type=None,
    )
    if not proof.executed or not proof.success:
        return None, proof.error or "The source did not return a sample value."
    return proof.sample_value, None


async def sample_calculated_measure(
    db,
    *,
    project_id: UUID,
    model_id: UUID,
    current_user: Any,
    expression: str,
    calc_agg_mode: str | None,
    default_agg: str = "sum",
    measure_name: str | None = None,
    structure: Any | None = None,
    udas: list[UserDefinedAttribute] | None = None,
) -> tuple[str | None, str | None]:
    """Read one bounded sample value for a proposed calculated expression."""
    structure = structure or await _load_model_structure(model_id, db)
    if udas is None:
        udas = list((await db.execute(
            select(UserDefinedAttribute).where(UserDefinedAttribute.model_id == model_id)
        )).scalars().all())
    transient = SimpleNamespace(
        id=uuid4(), model_id=model_id, name=measure_name or "__measure_sample",
        display_name=measure_name or "sample", description=None, display_folder=None,
        measure_type="calculated", expression=expression,
        calc_agg_mode=calc_agg_mode or CALCULATION_AS_WRITTEN,
        default_agg=default_agg, data_type="numeric", format=None,
        source_column_id=None, user_defined_attribute_id=None,
        user_defined_attribute_name=None, variant_kind=None,
        variant_of_measure_id=None, variant_n=None, is_hidden=False,
        is_additive=False, non_additive_declared=None,
        semi_additive_behavior=None, semi_additive_account_column_id=None,
        calendar_model_table_id=None, hierarchy_id=None,
        date_dimension_column_id=None, date_dimension_uda_id=None,
        cross_model_source_model_id=None, cross_model_source_measure_id=None,
        semantic_program_id=None, is_invalid=False, invalid_reason=None,
    )
    ref_measures = dict(structure.measures_by_name)
    ref_measures.setdefault(transient.name, transient)
    try:
        parse_expression(expression)
    except ExpressionValidationError as exc:
        return None, str(exc)
    leaves = calculated_leaf_measures(transient, structure)
    if not leaves:
        return None, "The calculation has no input measure to sample."
    table_ids = {_leaf_table_id(leaf, structure) for leaf in leaves}
    if len(table_ids) != 1 or None in table_ids:
        return None, (
            "A sample value is available when every input measure reads the same "
            "model table. This calculation reads more than one table."
        )
    table = structure.tables.get(next(iter(table_ids)))
    if table is None:
        return None, "The input measure's table is not in this model."
    table_columns = [column for column in structure.columns.values()
                     if column.model_table_id == table.id]
    table_column_names = {column.id for column in table_columns}
    table_udas = [uda for uda in udas if uda.table_id == table.id]

    def _operand(ref_meas: Any, ref_name: str) -> exp.Expression:
        if is_composite(ref_meas) or (
            getattr(ref_meas, "cross_model_source_model_id", None) is not None
        ):
            raise MeasureSampleError(
                f"Cannot sample a calculated measure that references composite or "
                f"cross-model measure {ref_name!r}."
            )
        if is_time_variant(ref_meas):
            raise MeasureSampleError(
                f"Cannot sample a calculated measure that references time comparison "
                f"{ref_name!r}."
            )
        if getattr(ref_meas, "semi_additive_behavior", None):
            raise MeasureSampleError(
                f"Cannot sample a calculated measure that references semi-additive "
                f"measure {ref_name!r}."
            )
        column = structure.columns.get(getattr(ref_meas, "source_column_id", None))
        if column is not None:
            if column.id not in table_column_names:
                raise MeasureSampleError(
                    "A sample value is available when every input measure reads the "
                    "same model table."
                )
            return exp.Column(this=exp.to_identifier(column.column_name, quoted=True))
        attribute_id = getattr(ref_meas, "user_defined_attribute_id", None)
        attribute = next((u for u in table_udas if u.id == attribute_id), None)
        if attribute is None:
            attribute = structure.attributes.get(attribute_id)
        if attribute is None or attribute.table_id != table.id:
            raise MeasureSampleError(
                f"Cannot resolve the source of measure {ref_name!r} for a sample value."
            )
        expanded = expand_uda_expression(
            attribute, table_udas, table_columns, owner_table=table,
        )
        try:
            return parse_scalar_expression(expanded, nothing_else=True)
        except ValueError as exc:
            raise MeasureSampleError(
                f"Cannot read the attribute behind measure {ref_name!r}: {exc}"
            ) from exc

    try:
        expression_sql = render_calculated_with_operand(
            transient, ref_measures_by_name=ref_measures, operand=_operand,
        )
    except (MeasureSampleError, ValueError) as exc:
        return None, str(exc)
    column_types = {
        column.column_name: column.data_type
        for column in table_columns if getattr(column, "data_type", None)
    }
    return await _sample_probe(
        db, project_id=project_id, current_user=current_user, table=table,
        column_types=column_types, expression_sql=expression_sql,
    )


async def sample_existing_measure(
    db, *, project_id: UUID, model_id: UUID, measure: Measure, current_user: Any,
) -> tuple[str | None, str | None]:
    if is_composite(measure):
        return None, "A composite measure cannot be an operand of another composite measure."
    if getattr(measure, "cross_model_source_model_id", None) is not None:
        return None, (
            "A sample value is not available for a measure taken from another model."
        )
    if is_time_variant(measure):
        return None, "A sample value is not available for a time comparison measure."
    if getattr(measure, "semi_additive_behavior", None):
        return None, "A sample value is not available for a semi-additive measure."
    if is_calculated(measure):
        return await sample_calculated_measure(
            db, project_id=project_id, model_id=model_id, current_user=current_user,
            expression=measure.expression or "",
            calc_agg_mode=getattr(measure, "calc_agg_mode", None),
            measure_name=measure.name, default_agg=measure.default_agg,
        )
    return await sample_calculated_measure(
        db, project_id=project_id, model_id=model_id, current_user=current_user,
        expression=f'measure("{measure.name}")', calc_agg_mode="expression_as_written",
        measure_name=f"{measure.name}_sample",
    )


def evaluate_numeric_expression(node: dict[str, Any], values: dict[str, Decimal | None]) -> Any:
    """Evaluate a validated composite expression over its operand sample values."""
    validate_numeric_expression(node)

    def _number(value: Any) -> Decimal | None:
        if value is None:
            return None
        constant = numeric_constant(value)
        return numeric_checked(numeric_to_decimal(constant))

    def _walk(value: Any) -> Any:
        if "const" in value:
            return _number(value["const"])
        if "ref" in value:
            operand_id = value["ref"]["operand_id"]
            if operand_id not in values:
                raise MeasureSampleError("A composite operand has no sample value.")
            return numeric_checked(values[operand_id])
        operator = value["op"]
        args = value["args"]
        if operator in {"and", "or", "not"}:
            parts = [_walk(arg) for arg in args]
            if operator == "not":
                return None if parts[0] is None else not parts[0]
            if operator == "and":
                if any(part is False for part in parts):
                    return False
                return None if any(part is None for part in parts) else True
            if any(part is True for part in parts):
                return True
            return None if any(part is None for part in parts) else False
        if operator in {"eq", "ne", "lt", "le", "gt", "ge"}:
            left, right = (_walk(arg) for arg in args)
            if left is None or right is None:
                return None
            return {
                "eq": left == right, "ne": left != right,
                "lt": left < right, "le": left <= right,
                "gt": left > right, "ge": left >= right,
            }[operator]
        if operator == "if":
            condition = _walk(args[0])
            return _walk(args[1] if condition else args[2])
        parts = [_walk(arg) for arg in args]
        if any(part is None for part in parts):
            return None
        if operator == "div" and parts[1] == 0:
            return None
        if operator == "sum":
            total = parts[0]
            for part in parts[1:]:
                total = calculate_numeric("add", total, part)
            return total
        if operator == "min":
            return min(parts)
        if operator == "max":
            return max(parts)
        if operator == "round" and len(parts) == 2:
            parts[1] = round_precision(args[1])
        return calculate_numeric(operator, *parts)

    result = _walk(node)
    if result is None:
        return None
    if isinstance(result, bool):
        return str(result).lower()
    return str(result)


async def sample_composite_measure(
    db, *, project_id: UUID, model_id: UUID, current_user: Any,
    composite_program: dict[str, Any], measure_name: str | None = None,
) -> tuple[str | None, str | None]:
    """Validate a proposed composite program and read one sample value."""
    from src.api._composite_measures import build_composite_program

    built = await build_composite_program(
        db, project_id=project_id, measure_name=measure_name or "sample_measure",
        composite_program=composite_program,
    )
    try:
        resolved = await resolve_semantic_program_references(db, project_id, built)
    except SemanticProgramReferenceError as exc:
        return None, str(exc)
    measures = {measure.id: measure for measure in resolved}
    values: dict[str, Decimal | None] = {}
    for operand in built["operands"]:
        operand_id = operand["id"]
        operand_model_id = UUID(operand["model_id"])
        measure_id = UUID(operand["measure_ids"][0])
        measure = measures.get(measure_id)
        if measure is None or measure.model_id != operand_model_id:
            return None, "A composite operand measure is missing from its model."
        sample, error = await sample_existing_measure(
            db, project_id=project_id, model_id=operand_model_id,
            measure=measure, current_user=current_user,
        )
        if error:
            return None, error
        if sample is None:
            values[operand_id] = None
            continue
        try:
            values[operand_id] = numeric_to_decimal(sample)
        except InvalidOperation:
            return None, f"Measure {measure.name!r} returned a non-numeric sample value."
    try:
        result = evaluate_numeric_expression(built["combine"], values)
    except ArithmeticError:
        return None, "The composite sample exceeds the supported numeric range."
    except (MeasureSampleError, ValueError) as exc:
        return None, str(exc)
    return (None if result is None else str(result)), None
