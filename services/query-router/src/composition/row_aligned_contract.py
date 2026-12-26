"""Pinned shape and deferred-evidence validation for row-aligned execution."""
from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from shared.connector_qualify import quote_identifier
from shared.db.runtime_workarea import WorkareaColumn
from shared.db.runtime_workarea_contracts import (
    type_kind,
    uuid_value,
    normalize_value,
)
from src.composition.semantic_expression import (
    NumericExpressionError,
    numeric_expression_references,
    validate_numeric_expression,
)
from src.composition.semantic_program import (
    PreparedSemanticAlignment,
    PreparedSemanticOperand,
    PreparedSemanticProgram,
)
from src.ir.logical_query import UnsupportedComposedQueryError

if TYPE_CHECKING:
    from src.api.query_contracts import DeferredExecutionEvidence


ROW_ALIGNED_VALUE_COLUMN = "__tessallite_operand_value"
_ALIGNMENT_ALIAS_PREFIX = "__tessallite_alignment_"
_NUMERIC_TYPES = frozenset({"NUMERIC", "INTEGER", "BIGINT", "SMALLINT"})


@dataclass(frozen=True, slots=True)
class ValidatedRowAlignedProgram:
    output_column: WorkareaColumn
    output_columns: tuple[WorkareaColumn, ...]
    output_source_refs: Mapping[str, tuple[str, str] | None]
    output_source_indices: Mapping[str, int | None]
    output_key_columns: tuple[WorkareaColumn, ...]
    output_keys: tuple[PreparedSemanticAlignment, ...]
    expression: Mapping[str, Any]
    reference_indices: Mapping[tuple[str, str], int]
    requires_one_row: bool = False
    #: Further calculated columns, by casefolded name, each with its own expression.
    column_expressions: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ValidatedRowAlignedOperand:
    prepared_index: int
    model_id: uuid.UUID
    origin_step_id: uuid.UUID
    rows: tuple[dict[str, Any], ...]
    key_columns: tuple[WorkareaColumn, ...]
    semantic_fingerprint: str | None = None
    reused_generation: Any | None = None


def refuse(detail: str) -> UnsupportedComposedQueryError:
    return UnsupportedComposedQueryError(
        f"The combined answer cannot be completed: {detail}"
    )


def uuid_or_refuse(value: Any, label: str) -> uuid.UUID:
    try:
        return uuid_value(value, label)
    except (TypeError, ValueError) as exc:
        raise refuse(f"{label} is not a valid UUID") from exc


def _safe_name(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise refuse(f"{label} is not a safe non-empty identifier")
    name = value.strip()
    try:
        quote_identifier("postgresql", name)
    except (TypeError, ValueError) as exc:
        raise refuse(f"{label} is not a safe identifier") from exc
    return name


def _prepared_alignment_pairs(
    output_keys: Any,
    declared_alignment: Any,
    *, allow_empty: bool = False,
) -> tuple[tuple[PreparedSemanticAlignment, Mapping[str, Any]], ...]:
    """Match prepared keys to their full deployed declaration by stable ID."""
    # An empty tuple is the grand total (roll-up to zero keys, Bug-10335).
    if not isinstance(output_keys, tuple):
        raise refuse("a row-aligned program requires pinned output alignment metadata")
    if not isinstance(declared_alignment, list) or (not declared_alignment and not allow_empty):
        raise refuse("the pinned output alignment declaration is malformed")

    declared_by_spec: dict[tuple[uuid.UUID, int], Mapping[str, Any]] = {}
    declared_positions: dict[tuple[uuid.UUID, int], int] = {}
    for index, declaration in enumerate(declared_alignment):
        if not isinstance(declaration, Mapping):
            raise refuse(f"pinned output alignment {index} is malformed")
        conformed_id = uuid_or_refuse(
            declaration.get("conformed_dimension_id"),
            f"output alignment {index} conformed_dimension_id",
        )
        grain_rank = declaration.get("grain_rank")
        if (
            isinstance(grain_rank, bool)
            or not isinstance(grain_rank, int)
            or grain_rank < 0
        ):
            raise refuse(f"output alignment {index} grain_rank is invalid")
        spec = (conformed_id, grain_rank)
        if spec in declared_by_spec:
            raise refuse("pinned output alignment dimensions must be unique")
        declared_by_spec[spec] = declaration
        declared_positions[spec] = index

    pairs: list[tuple[PreparedSemanticAlignment, Mapping[str, Any]]] = []
    seen_specs: set[tuple[uuid.UUID, int]] = set()
    previous_position = -1
    for index, item in enumerate(output_keys):
        if not isinstance(item, PreparedSemanticAlignment) or not item.is_conformed:
            raise refuse(f"pinned output alignment {index} is malformed")
        grain_rank = item.grain_rank
        if (
            isinstance(grain_rank, bool)
            or not isinstance(grain_rank, int)
            or grain_rank < 0
        ):
            raise refuse(f"prepared output alignment {index} grain_rank is invalid")
        spec = (
            uuid_or_refuse(
                item.conformed_dimension_id,
                f"prepared output alignment {index} conformed_dimension_id",
            ),
            grain_rank,
        )
        if spec in seen_specs:
            raise refuse("prepared output alignment dimensions must be unique")
        declaration = declared_by_spec.get(spec)
        if declaration is None:
            raise refuse(
                f"prepared output alignment {index} is not declared by the pinned program"
            )
        position = declared_positions[spec]
        if position <= previous_position:
            raise refuse(
                "prepared output alignment must preserve the declared key order"
            )
        previous_position = position
        seen_specs.add(spec)
        pairs.append((item, declaration))
    return tuple(pairs)


def _alignment_alias(index: int) -> str:
    return f"{_ALIGNMENT_ALIAS_PREFIX}{index}"


def child_expected_columns(
    prepared: PreparedSemanticOperand,
    key_count: int,
) -> tuple[str, ...]:
    alignment = getattr(prepared, "alignment", None)
    if not isinstance(alignment, tuple) or len(alignment) != key_count:
        raise refuse(
            "each conforming child must carry one pinned source dimension "
            "for every alignment key"
        )
    source_key_names: list[str] = []
    for index, item in enumerate(alignment):
        name = getattr(item, "dimension_name", None)
        if not isinstance(name, str) or not name.strip():
            raise refuse(f"child alignment key {index} has no source dimension name")
        source_key_names.append(name)
    if len({name.casefold() for name in source_key_names}) != len(source_key_names):
        raise refuse("child alignment source dimension names must be unique")
    logical = getattr(prepared, "logical_query", None)
    expressions = getattr(logical, "select_expressions", None) or []
    expected = tuple(source_key_names) + (
        ROW_ALIGNED_VALUE_COLUMN,
    )
    aliases = tuple(getattr(item, "alias", None) for item in expressions)
    expected_aliases = (None,) * key_count + (ROW_ALIGNED_VALUE_COLUMN,)
    if aliases != expected_aliases:
        raise refuse(
            "each conforming child must retain bare source dimensions in "
            "declaration order followed by one numeric value"
        )
    return expected


def _numeric_value(value: Any, label: str) -> Decimal | int | None:
    try:
        value = normalize_value(value, WorkareaColumn(ROW_ALIGNED_VALUE_COLUMN, "NUMERIC"))
    except (TypeError, ValueError) as exc:
        raise refuse(f"{label} must be a finite number or NULL") from exc
    if value is None:
        return None
    if isinstance(value, bool):
        raise refuse(f"{label} must be a finite number or NULL")
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise refuse(f"{label} must be a finite number or NULL")
        return value
    if isinstance(value, int):
        return value
    raise refuse(f"{label} must be a finite number or NULL")


def origin_step_id(evidence: "DeferredExecutionEvidence") -> uuid.UUID:
    draft = getattr(evidence, "receipt_draft", None)
    payload = getattr(draft, "payload", None)
    payload_step = None
    if isinstance(payload, Mapping):
        observation = payload.get("observation")
        if isinstance(observation, Mapping):
            step = observation.get("step")
            if isinstance(step, Mapping):
                payload_step = step.get("step_id")
    decision_step = getattr(getattr(evidence, "decision", None), "step_id", None)
    candidates = [item for item in (decision_step, payload_step) if item is not None]
    if not candidates:
        raise refuse("each conforming child evidence item must carry an origin step id")
    parsed = [uuid_or_refuse(item, "origin_step_id") for item in candidates]
    if len(parsed) == 2 and parsed[0] != parsed[1]:
        raise refuse("child receipt and route decision step ids disagree")
    return parsed[0]


def _validate_child_scope(
    prepared: PreparedSemanticOperand,
    evidence: "DeferredExecutionEvidence",
    *,
    tenant_id: str,
    project_id: uuid.UUID,
) -> uuid.UUID:
    """The operand ran in the parent's tenant and project, on its own model.

    The scope is read from the governed execution itself: the tenant it ran
    for and the model it was bound to. The receipt draft is an internal log
    and may be absent; when it is present it must agree too.
    """
    model_id = uuid_or_refuse(prepared.model_id, "prepared model_id")
    draft = getattr(evidence, "receipt_draft", None)
    bound_model = getattr(getattr(evidence, "bound", None), "model", None)
    if bound_model is None or uuid_or_refuse(
        getattr(bound_model, "id", None), "bound model_id"
    ) != model_id:
        raise refuse("child evidence bound model scope does not match its prepared operand")
    executed_tenant = getattr(evidence, "tenant_id", None)
    if executed_tenant is None:
        executed_tenant = getattr(draft, "tenant_id", None)
    if executed_tenant != tenant_id:
        raise refuse("child tenant scope does not match the parent request")
    executed_project = getattr(bound_model, "project_id", None)
    if executed_project is None:
        executed_project = getattr(draft, "project_id", None)
    if uuid_or_refuse(executed_project, "child project_id") != project_id:
        raise refuse("child project scope does not match the parent request")
    if draft is not None:
        if getattr(draft, "tenant_id", None) != tenant_id:
            raise refuse("child receipt tenant scope does not match the parent request")
        if uuid_or_refuse(getattr(draft, "project_id", None), "receipt project_id") != project_id:
            raise refuse("child receipt project scope does not match the parent request")
        if uuid_or_refuse(getattr(draft, "model_id", None), "receipt model_id") != model_id:
            raise refuse("child receipt model scope does not match its prepared operand")
    return model_id


def _output_declaration(
    program: PreparedSemanticProgram,
) -> tuple[
    WorkareaColumn,
    tuple[WorkareaColumn, ...],
    Mapping[str, tuple[str, str] | None],
    tuple[WorkareaColumn, ...],
    tuple[PreparedSemanticAlignment, ...],
    Mapping[str, Mapping[str, Any]],
]:
    declaration = getattr(getattr(program, "selected", None), "semantic_program", None)
    if not isinstance(declaration, Mapping):
        raise refuse("the pinned semantic-program declaration is malformed")
    # Only a program the router built for this request may carry further
    # calculated columns; the schema refuses them in saved declarations.
    transient = bool((getattr(program.selected, "declaration", None) or {}).get("ordinary_derived"))
    output = declaration.get("output")
    if not isinstance(output, Mapping) or output.get("shape") not in {
        "row_aligned", "scalar", "measure",
    }:
        raise refuse("the pinned output declaration has an unsupported shape")
    is_total = output["shape"] in {"scalar", "measure"}
    columns = output.get("columns")
    if is_total and (not isinstance(columns, list) or len(columns) != 1):
        raise refuse("a numeric output declaration must contain exactly one column")
    if not isinstance(columns, list) or not columns:
        raise refuse("a row-aligned output must contain numeric columns")
    declared_columns: dict[str, WorkareaColumn] = {}
    declared_sources: dict[str, tuple[str, str] | None] = {}
    column_expressions: dict[str, Mapping[str, Any]] = {}
    computed_name: str | None = None
    for index, declaration_item in enumerate(columns):
        if not isinstance(declaration_item, Mapping):
            raise refuse(f"row-aligned output column {index} is malformed")
        output_name = _safe_name(
            declaration_item.get("name"),
            f"row-aligned output column {index} name",
        )
        output_type = declaration_item.get("data_type")
        if not isinstance(output_type, str):
            raise refuse(f"row-aligned output column {index} has no data type")
        try:
            _normalized, output_canonical = type_kind(output_type)
        except ValueError as exc:
            raise refuse(
                f"row-aligned output column {index} has an unsupported data type"
            ) from exc
        if output_canonical not in _NUMERIC_TYPES:
            raise refuse("row-aligned output columns must use exact numeric types")
        name_key = output_name.casefold()
        if name_key in declared_columns:
            raise refuse("row-aligned output column names must be unique")
        source = declaration_item.get("source")
        column_expression = declaration_item.get("combine")
        if column_expression is not None:
            if not transient or source is not None or is_total:
                raise refuse(f"row-aligned output column {index} carries an unsupported calculation")
            column_expressions[name_key] = _numeric_expression(column_expression)
            source_ref = None
        elif source is None:
            if computed_name is not None:
                raise refuse("a row-aligned output may contain only one calculated column")
            computed_name = output_name
            source_ref = None
        elif isinstance(source, Mapping) and set(source) == {"operand_id", "measure_id"}:
            source_ref = (
                str(uuid_or_refuse(source.get("operand_id"), "output source operand_id")),
                str(uuid_or_refuse(source.get("measure_id"), "output source measure_id")),
            )
        else:
            raise refuse(f"row-aligned output column {index} source is malformed")
        declared_columns[name_key] = WorkareaColumn(output_name, output_canonical)
        declared_sources[name_key] = source_ref
    if computed_name is None and (column_expressions or not any(
        ref is not None for ref in declared_sources.values()
    )):
        raise refuse("a row-aligned output requires one calculated column")
    # Sourced-only ordinary alignment publishes measure columns only; authored
    # calculations still require exactly one source=None calculated column.

    output_keys = getattr(program, "output_alignment", None)
    declared_alignment = output.get("alignment")
    if is_total:
        # Bug-11082: totals already have zero keys. Preserve the pinned shape;
        # do not manufacture a row-aligned declaration to enable workarea reuse.
        if output_keys != () or declared_alignment not in (None, []):
            raise refuse("a scalar or measure total cannot carry alignment keys")
        if computed_name is None:
            raise refuse("a numeric total requires one calculated column")
        alignment_pairs = ()
    else:
        alignment_pairs = _prepared_alignment_pairs(output_keys, declared_alignment,
            allow_empty=bool(getattr(program.selected, "declaration", {}).get("ordinary_derived")))

    key_columns: list[WorkareaColumn] = []
    names_seen = set(declared_columns)
    comparisons = program.key_comparisons or (None,) * len(alignment_pairs)
    if len(comparisons) != len(alignment_pairs):
        raise refuse("the key comparison must match the declared alignment")
    for index, (item, declaration_item) in enumerate(alignment_pairs):
        conformed_id = uuid_or_refuse(
            declaration_item.get("conformed_dimension_id"),
            f"output alignment {index} conformed_dimension_id",
        )
        grain_rank = declaration_item.get("grain_rank")
        if (
            isinstance(grain_rank, bool)
            or not isinstance(grain_rank, int)
            or grain_rank < 0
            or uuid_or_refuse(item.conformed_dimension_id, "prepared conformed_dimension_id")
            != conformed_id
            or item.grain_rank != grain_rank
            or item.compatibility not in {"exact", "rollup"}
        ):
            raise refuse(f"pinned output alignment {index} does not match its declaration")
        key_name = _safe_name(item.semantic_key, f"output alignment {index} semantic_key")
        if key_name.casefold() in names_seen:
            raise refuse("alignment and numeric output names must not collide")
        names_seen.add(key_name.casefold())
        try:
            _normalized, key_type = type_kind(item.key_data_type)
        except ValueError as exc:
            raise refuse(f"output alignment {index} has an unsupported key type") from exc
        comparison = comparisons[index]
        if comparison is not None and key_type != "TEXT":
            raise refuse("only a text alignment key can use a source collation")
        key_columns.append(WorkareaColumn(_alignment_alias(index), key_type, collation=comparison))
    requested = tuple(getattr(program, "requested_output_columns", ()) or ())
    if not requested:
        requested = tuple(column.name for column in declared_columns.values())
    requested_keys = [name.casefold() for name in requested]
    if len(requested_keys) != len(set(requested_keys)) or any(
        key not in declared_columns for key in requested_keys
    ):
        raise refuse("requested row-aligned outputs do not match the declaration")
    if computed_name is not None and computed_name.casefold() not in requested_keys:
        raise refuse("the calculated row-aligned output must be requested")
    if computed_name is None and any(
        declared_sources[key] is None for key in requested_keys
    ):
        raise refuse("a row-aligned output requires one calculated column")
    if any(key not in requested_keys for key in column_expressions):
        raise refuse("every calculated row-aligned output must be requested")
    output_columns = tuple(declared_columns[key] for key in requested_keys)
    output_sources = {key: declared_sources[key] for key in requested_keys}
    primary_key = (
        computed_name.casefold()
        if computed_name is not None
        else requested_keys[0]
    )
    output_column = declared_columns[primary_key]
    return (
        output_column,
        output_columns,
        output_sources,
        tuple(key_columns),
        tuple(output_keys),
        column_expressions,
    )


def _numeric_expression(expression: Any) -> Mapping[str, Any]:
    if not isinstance(expression, Mapping):
        raise refuse("the pinned combine declaration is malformed")
    try:
        validate_numeric_expression(expression)
    except NumericExpressionError as exc:
        raise refuse(str(exc)) from exc
    return expression


def _combine_expression(program: PreparedSemanticProgram) -> Mapping[str, Any]:
    declaration = getattr(getattr(program, "selected", None), "semantic_program", None)
    return _numeric_expression(
        declaration.get("combine") if isinstance(declaration, Mapping) else None
    )


def validate_program(program: PreparedSemanticProgram) -> ValidatedRowAlignedProgram:
    operands = getattr(program, "operands", None)
    if not isinstance(operands, tuple) or not operands:
        raise refuse("the prepared row-aligned program has no distinct operands")
    (
        output_column,
        output_columns,
        output_source_refs,
        key_columns,
        output_keys,
        column_expressions,
    ) = _output_declaration(program)
    expression = _combine_expression(program)
    declaration = getattr(getattr(program, "selected", None), "semantic_program", None)
    declared_operands = declaration.get("operands") if isinstance(declaration, Mapping) else None
    if not isinstance(declared_operands, list) or not declared_operands:
        raise refuse("the pinned operand declaration is malformed")
    if declaration["output"]["shape"] == "scalar" and (
        len(declared_operands) != 2 or not 1 <= len(operands) <= 2
    ):
        raise refuse("the scalar composite requires exactly two declared operands")
    declared_ids: set[str] = set()
    for index, declared_operand in enumerate(declared_operands):
        if not isinstance(declared_operand, Mapping):
            raise refuse(f"declared operand {index} is malformed")
        declared_id = str(uuid_or_refuse(declared_operand.get("id"), f"declared operand {index} id"))
        if declared_id in declared_ids:
            raise refuse("declared operand IDs must be unique")
        declared_ids.add(declared_id)

    refs = getattr(program, "combine_refs", None)
    try:
        expression_references = numeric_expression_references(expression)
    except NumericExpressionError as exc:
        raise refuse(str(exc)) from exc
    if not isinstance(refs, tuple) or len(refs) != len(expression_references):
        raise refuse("prepared expression references do not match its declaration")
    prepared_ids: set[str] = set()
    for index, operand in enumerate(operands):
        operand_ids = getattr(operand, "operand_ids", None)
        if not isinstance(operand_ids, tuple) or not operand_ids:
            raise refuse(f"prepared operand {index} identity list is malformed")
        for operand_id in operand_ids:
            canonical = str(uuid_or_refuse(operand_id, f"prepared operand {index} id"))
            if canonical in prepared_ids:
                raise refuse("prepared operand IDs must be unique across physical operands")
            prepared_ids.add(canonical)
        uuid_or_refuse(operand.model_id, f"prepared operand {index} model_id")
        uuid_or_refuse(operand.fact_group_id, f"prepared operand {index} fact_group_id")
        uuid_or_refuse(operand.measure_id, f"prepared operand {index} measure_id")
        alignment = getattr(operand, "alignment", None)
        if not isinstance(alignment, tuple) or len(alignment) != len(output_keys):
            raise refuse(f"prepared operand {index} alignment metadata is malformed")
        missing_key = any(not getattr(item, "is_conformed", False) for item in alignment)
        non_conformed = bool(getattr(operand, "non_conformed", False))
        # Preparation also marks an operand non-conformed when it cannot bind
        # a filter-only field. That field is absent from the projected keys.
        if (missing_key and not non_conformed) or (
            non_conformed and declaration["output"]["shape"] != "row_aligned"
        ):
            raise refuse(f"prepared operand {index} conformed marker is inconsistent")
        for key_index, (item, output_key) in enumerate(zip(alignment, output_keys, strict=True)):
            if not isinstance(item, PreparedSemanticAlignment):
                raise refuse(f"prepared operand {index} alignment {key_index} is malformed")
            if (
                item.semantic_key != output_key.semantic_key
                or item.key_data_type != output_key.key_data_type
                or item.conformed_dimension_id != output_key.conformed_dimension_id
                or item.grain_rank != output_key.grain_rank
                or item.is_conformed and item.compatibility not in {"exact", "rollup"}
            ):
                raise refuse(f"prepared operand {index} alignment metadata is incompatible")
    if prepared_ids != declared_ids:
        raise refuse("declared operand IDs do not match prepared operand IDs")

    reference_indices: dict[tuple[str, str], int] = {}
    for raw_ref, reference in zip(expression_references, refs, strict=True):
        operand_id = str(uuid_or_refuse(raw_ref[0], "combine operand id"))
        measure_id = str(uuid_or_refuse(raw_ref[1], "combine measure id"))
        reference_key = (
            str(uuid_or_refuse(getattr(reference, "operand_id", None), "prepared combine operand id")),
            str(uuid_or_refuse(getattr(reference, "measure_id", None), "prepared combine measure id")),
        )
        prepared_index = getattr(reference, "prepared_operand_index", None)
        if (
            isinstance(prepared_index, bool)
            or not isinstance(prepared_index, int)
            or not 0 <= prepared_index < len(operands)
        ):
            raise refuse("prepared expression references do not match distinct operands")
        operand = operands[prepared_index]
        prepared_operand_ids = {
            str(uuid_or_refuse(item, "prepared operand id"))
            for item in operand.operand_ids
        }
        if (
            (operand_id, measure_id) != reference_key
            or operand_id not in prepared_operand_ids
            or str(uuid_or_refuse(operands[prepared_index].measure_id, "prepared measure id"))
            != measure_id
        ):
            raise refuse("prepared expression references do not match distinct operands")
        existing = reference_indices.setdefault((operand_id, measure_id), prepared_index)
        if existing != prepared_index:
            raise refuse("one expression reference maps to multiple prepared operands")
    prepared_source_indices: dict[tuple[str, str], int] = {}
    for index, operand in enumerate(operands):
        measure_id = str(
            uuid_or_refuse(operand.measure_id, f"prepared operand {index} measure_id")
        )
        for operand_id in getattr(operand, "operand_ids", ()) or ():
            key = (
                str(uuid_or_refuse(operand_id, f"prepared operand {index} id")),
                measure_id,
            )
            existing = prepared_source_indices.setdefault(key, index)
            if existing != index:
                raise refuse(
                    "one output source maps to multiple prepared operands"
                )
    # A further calculated column reads prepared operands by their declared
    # identity, exactly as a sourced output column does.
    for output_name, column_expression in column_expressions.items():
        for raw_ref in numeric_expression_references(column_expression):
            reference_key = (
                str(uuid_or_refuse(raw_ref[0], "combine operand id")),
                str(uuid_or_refuse(raw_ref[1], "combine measure id")),
            )
            prepared_index = reference_indices.get(reference_key, prepared_source_indices.get(reference_key))
            if prepared_index is None:
                raise refuse(f"row-aligned output {output_name!r} references an unprepared operand")
            reference_indices.setdefault(reference_key, prepared_index)
    output_source_indices: dict[str, int | None] = {}
    for output_name, source_ref in output_source_refs.items():
        if source_ref is None:
            output_source_indices[output_name] = None
            continue
        prepared_index = reference_indices.get(source_ref)
        if prepared_index is None:
            prepared_index = prepared_source_indices.get(source_ref)
        if prepared_index is None:
            raise refuse(
                f"row-aligned output source {output_name!r} has no prepared operand"
            )
        output_source_indices[output_name] = prepared_index
    if getattr(program, "combine_operator", None) != validate_numeric_expression(expression):
        raise refuse("prepared combine operator does not match its declaration")
    return ValidatedRowAlignedProgram(
        output_column=output_column,
        output_columns=output_columns,
        output_source_refs=output_source_refs,
        output_source_indices=output_source_indices,
        output_key_columns=key_columns,
        output_keys=output_keys,
        expression=expression,
        reference_indices=reference_indices,
        requires_one_row=declaration["output"]["shape"] in {"scalar", "measure"},
        column_expressions=column_expressions,
    )


def validate_evidence(
    prepared: PreparedSemanticOperand,
    evidence: "DeferredExecutionEvidence",
    *,
    prepared_index: int,
    key_columns: tuple[WorkareaColumn, ...],
    tenant_id: str,
    project_id: uuid.UUID,
    requires_one_row: bool = False,
) -> ValidatedRowAlignedOperand:
    if evidence is None:
        raise refuse("every conforming prepared operand requires deferred evidence")
    expected = child_expected_columns(prepared, len(key_columns))
    if tuple(getattr(evidence, "columns", ()) or ()) != expected:
        raise refuse("child result columns do not match pinned source dimensions")
    reused = getattr(evidence, "reused_generation", None)
    model_id = _validate_child_scope(
        prepared,
        evidence,
        tenant_id=tenant_id,
        project_id=project_id,
    )
    # Lane 5: the working table is keyed by the secured (governed) query.
    fingerprint = secured_fingerprint(
        prepared, decision=evidence.decision,
        artifact_refreshed_at=getattr(evidence, "reuse_artifact_refreshed_at", None),
    )
    # Bug-10041: PUBLISHED reuse skips source rows; staging attaches the
    # generation. Column identity was already checked against the pin above.
    if reused is not None:
        return ValidatedRowAlignedOperand(
            prepared_index=prepared_index,
            model_id=model_id,
            origin_step_id=origin_step_id(evidence),
            rows=(),
            key_columns=key_columns,
            semantic_fingerprint=fingerprint,
            reused_generation=reused,
        )
    rows = getattr(evidence, "rows", None)
    if not isinstance(rows, (tuple, list)):
        raise refuse("child result rows must be an ordered sequence")
    if requires_one_row and len(rows) != 1:
        raise refuse("each child result must contain exactly one row")
    staged_rows: list[dict[str, Any]] = []
    for row_index, row in enumerate(rows):
        if not isinstance(row, Mapping) or set(row) != set(expected):
            raise refuse(f"child result row {row_index} has unexpected columns")
        staged: dict[str, Any] = {}
        for key_index, key_column in enumerate(key_columns):
            try:
                staged[key_column.name] = normalize_value(row[expected[key_index]], key_column)
            except (TypeError, ValueError) as exc:
                raise refuse(
                    f"child alignment key {key_index} has a value incompatible with its pinned type"
                ) from exc
        staged[ROW_ALIGNED_VALUE_COLUMN] = _numeric_value(
            row[ROW_ALIGNED_VALUE_COLUMN],
            f"child row {row_index} numeric value",
        )
        staged_rows.append(staged)
    return ValidatedRowAlignedOperand(
        prepared_index=prepared_index,
        model_id=model_id,
        origin_step_id=origin_step_id(evidence),
        rows=tuple(staged_rows),
        key_columns=key_columns,
        semantic_fingerprint=fingerprint,
    )


def secured_fingerprint(
    prepared: Any, *, decision: Any = None, artifact_refreshed_at: datetime | None = None,
) -> str | None:
    """Reuse key of one operand's working table (revival plan Lane 5, owner decision).

    Working tables are built after security (rule 4): the operand's rows come from the
    router's final governed query, with the Persona allow-list, CLS, RLS and default
    filters already applied. The key is therefore that final query (plus the model and
    the route it reads), not the logical query formed before governed preparation
    (``Bug-10312``). A user whose effective security differs has a different secured
    query and never meets another user's table.

    A user-mapping rule compiles to a subquery whose text does not change when a
    mapping row is revoked, so — as for every materialization (the safe-RLS
    condition) — such an operand is never reused: ``None``.

    The SQL is hashed exactly as sent: normalising whitespace would also change
    string literals, so ``'A  B'`` and ``'A B'`` would share one table. The key also
    carries the source the rows were read from (``decision.source_binding``) and
    the model's data epoch, which every refresh of an aggregate or pocket moves; an
    operand without them is never reused. Aggregate and pocket keys also bind
    the successful refresh timestamp of the rows that were staged.
    """
    if decision is None:
        decision = getattr(prepared, "decision", None)
    sql = getattr(decision, "rewritten_query", None)
    if not isinstance(sql, str) or not sql.strip():
        return None
    compiled = getattr(decision, "security_compiled", None)
    if compiled is not None and getattr(compiled, "mapping_source_ids", None):
        return None
    binding = getattr(decision, "source_binding", None)
    connection_id = str(getattr(binding, "source_connection_id", "") or "")
    routing = str(getattr(binding, "routing_fingerprint", "") or "")
    epoch = getattr(decision, "model_data_epoch", None)
    if not connection_id or not routing or not isinstance(epoch, int):
        return None
    route_type = str(getattr(decision, "route_type", "") or "")
    if route_type in {"aggregate", "pocket"} and artifact_refreshed_at is None:
        return None
    identity = {
        "version": 5,
        "model_data_epoch": epoch,
        "source_connection_id": connection_id,
        "source_routing_fingerprint": routing,
        "model_id": str(getattr(prepared, "model_id", "") or ""),
        "route_type": route_type,
        "aggregate_id": str(getattr(decision, "aggregate_id", "") or ""),
        "pocket_id": str(getattr(decision, "pocket_id", "") or ""),
        "dialect": str(getattr(decision, "target_dialect", None) or getattr(decision, "source_dialect", None) or ""),
        "sql": sql,
    }
    if artifact_refreshed_at is not None and route_type in {"aggregate", "pocket"}:
        identity["artifact_refreshed_at"] = artifact_refreshed_at.astimezone(timezone.utc).isoformat()
    return hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()


__all__ = [
    "secured_fingerprint",
    "ROW_ALIGNED_VALUE_COLUMN",
    "ValidatedRowAlignedOperand",
    "ValidatedRowAlignedProgram",
    "child_expected_columns",
    "origin_step_id",
    "refuse",
    "uuid_or_refuse",
    "validate_evidence",
    "validate_program",
]
