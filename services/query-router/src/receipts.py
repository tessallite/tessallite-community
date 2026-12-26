"""Build the redacted runtime evidence for a successful analytical answer.

The query-router already owns the canonical bound query and route decision.
This module is deliberately a pure adapter from those objects to the shared
typed runtime receipt contract.  It never parses SQL, reads source rows, or
consults a second semantic/security authority.
"""
from __future__ import annotations

import hashlib
import math
import uuid
from collections.abc import Mapping
from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

from shared.db.runtime import ExecutionReceiptDraft, receipt_content_hash
from shared.schemas.measure_kinds import default_aggregation
from shared.security.predicate_compiler import has_active_rules


def _uuid_text(value: Any, *, field: str) -> str:
    try:
        return str(uuid.UUID(str(value)))
    except (TypeError, ValueError, AttributeError) as exc:
        raise ValueError(f"bound receipt {field} is not a valid UUID") from exc


def _optional_uuid_text(value: Any) -> str | None:
    if value is None:
        return None
    return _uuid_text(value, field="identity")


def _id_or_none(value: Any) -> str | None:
    if value is None:
        return None
    return str(value)


def _expression_digest(value: Any) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _json_safe(value: Any, *, field: str) -> Any:
    """Convert known typed query values without a lossy ``default=str``."""
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"bound receipt {field} contains a non-finite number")
        return value
    if isinstance(value, (uuid.UUID, date, datetime)):
        return str(value)
    if isinstance(value, Decimal):
        return {"type": "decimal", "value": str(value)}
    if isinstance(value, Mapping):
        return {
            str(key): _json_safe(nested, field=f"{field}.{key}")
            for key, nested in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_json_safe(item, field=f"{field}[]") for item in value]
    raise ValueError(f"bound receipt {field} contains an unsupported value")


def _measure_evidence(measure: Any) -> dict[str, Any]:
    expression = getattr(measure, "expression", None)
    return {
        "id": _uuid_text(getattr(measure, "id", None), field="measure_id"),
        "name": str(getattr(measure, "name", "")),
        "default_aggregation": default_aggregation(measure),
        "measure_type": str(getattr(measure, "measure_type", "standard")),
        "expression_present": bool(isinstance(expression, str) and expression.strip()),
        "expression": (
            expression.strip()
            if isinstance(expression, str) and expression.strip()
            else None
        ),
        "expression_sha256": _expression_digest(expression),
    }


def _dimension_evidence(dimension: Any) -> dict[str, Any]:
    dimension_id = str(getattr(dimension, "id", None))
    provenance: dict[str, Any] = {}
    if getattr(dimension, "is_hierarchy_level", False) is True:
        hierarchy_id = _uuid_text(getattr(dimension, "hierarchy_id", None), field="hierarchy_id")
        level_id = _uuid_text(getattr(dimension, "hierarchy_level_id", None), field="hierarchy_level_id")
        if dimension_id != f"hlevel-{level_id}":
            raise ValueError("bound receipt hierarchy dimension_id disagrees with hierarchy_level_id")
        uda_id = _optional_uuid_text(getattr(dimension, "user_defined_attribute_id", None))
        column_id = _optional_uuid_text(getattr(dimension, "source_column_id", None))
        if (column_id is None) == (uda_id is None):
            raise ValueError("bound receipt hierarchy level requires exactly one key attribute")
        provenance = {
            "is_hierarchy_level": True, "hierarchy_id": hierarchy_id,
            "hierarchy_level_id": level_id, "user_defined_attribute_id": uda_id,
        }
    else:
        dimension_id = _uuid_text(getattr(dimension, "id", None), field="dimension_id")
    return {
        "id": dimension_id,
        "name": str(getattr(dimension, "name", "")),
        "source_column_id": _optional_uuid_text(
            getattr(dimension, "source_column_id", None)
        ),
        **provenance,
    }


def _security_rule_ids(decision: Any) -> list[str]:
    result: list[str] = []
    for rule in getattr(decision, "security_rules_applied", None) or []:
        if isinstance(rule, Mapping):
            value = rule.get("id") or rule.get("rule_id")
        else:
            value = rule
        if value is not None:
            result.append(str(value))
    return sorted(set(result))


def retained_result_scope_fingerprint(
    *, model: Any, persona: Any, compiled: Any,
    fact_group_id: Any = None,
) -> str | None:
    """Record the execution owner's row scope, never an access grant.

    Bug-11211: current binding proves field access, not that historical rows
    satisfy a changed population. Mutable mapping rows have no reconstructible
    historical scope, just as they cannot authorize working-table reuse.
    """
    version = getattr(model, "deployed_version_id", None)
    epoch = getattr(model, "deploy_epoch", None)
    if version is None or not isinstance(epoch, int) or isinstance(epoch, bool):
        return None
    bypass = bool(getattr(persona, "bypass_row_security", False))
    if not bypass and compiled is not None and not hasattr(compiled, "active_rule_ids"):
        return None
    effective = compiled if not bypass and has_active_rules(compiled) else None
    if effective is not None and getattr(effective, "mapping_source_ids", ()):
        return None
    if effective is not None and not isinstance(getattr(effective, "sql_expression", None), str):
        return None
    scope = {
        "model_id": _uuid_text(getattr(model, "id", None), field="model_id"),
        "deployed_version_id": _uuid_text(version, field="deployed_version_id"),
        "deploy_epoch": epoch,
        "fact_group_id": _optional_uuid_text(fact_group_id),
        "default_filters": _json_safe(
            getattr(persona, "default_filters", None) or {}, field="security.default_filters",
        ),
        "bypass_row_security": bypass,
        "row_policy": {
            "rule_ids": sorted(effective.active_rule_ids),
            "sql_expression": effective.sql_expression,
            "column_owners": list(effective.security_column_owners),
            "connector": effective.compile_connector,
        } if effective is not None else None,
    }
    return receipt_content_hash(scope)


def source_observation_kind(source: Any, executed_source_kind: Any = None) -> str | None:
    """The connector execution evidence reports for a step's source or target.

    A source route reports the connector of the connection it executed on
    (``RouteDecision.executed_source_kind``); the source row's stored
    ``source_type`` is a copy that can lag the connection. A target, and a
    step with no recorded connector, keep their own stored type.
    """
    if isinstance(executed_source_kind, str) and executed_source_kind:
        return executed_source_kind
    kind = getattr(source, "source_type", None) or getattr(source, "target_type", None)
    return str(kind) if kind is not None else None


def _source_evidence(source: Any, decision: Any) -> dict[str, Any] | None:
    if source is None:
        return None
    source_id = getattr(source, "id", None)
    if source_id is None:
        return None
    return {
        "id": _uuid_text(source_id, field="source_id"),
        "kind": source_observation_kind(
            source, getattr(decision, "executed_source_kind", None),
        ),
        "project_connection_id": _optional_uuid_text(
            getattr(source, "project_connection_id", None)
        ),
    }


def _materialization_generation_evidence(decision: Any) -> dict[str, Any] | None:
    """Return the admitted artifact generation, never a freshness verdict.

    ``ResultFreshness`` says whether a served artifact is live or stale. It is
    not a generation identity and must not be persisted as one. The router
    already carries the exact admission stamp needed for an aggregate or
    pocket route, so receipts copy those fields verbatim.
    """
    generation = getattr(decision, "admitted_generation", None)
    if generation is None:
        return None
    evidence = {
        "status": getattr(generation, "status", None),
        "active_refresh_run_id": getattr(generation, "active_refresh_run_id", None),
        "physical_table_name": getattr(generation, "physical_table_name", None),
        "target_schema": getattr(generation, "target_schema", None),
        "target_id": getattr(generation, "target_id", None),
    }
    if not any(value is not None for value in evidence.values()):
        return None
    return {
        key: (str(value) if value is not None else None)
        for key, value in evidence.items()
    }


def _reason_digest(reason: Any) -> str | None:
    if not reason:
        return None
    return hashlib.sha256(str(reason).encode("utf-8")).hexdigest()


def _derived_expression_evidence(expression: Any) -> dict[str, Any]:
    return {
        "fingerprint": str(getattr(expression, "expression_fingerprint", "")),
        "canonical_expression": str(
            getattr(expression, "canonical_sql", "")
        ),
        "occurrence_ids": [
            str(item) for item in (getattr(expression, "occurrence_ids", ()) or ())
        ],
        "inputs": [
            {
                "model_id": str(getattr(item, "model_id", "")),
                "table_id": str(getattr(item, "table_id", "")),
                "column_id": str(getattr(item, "column_id", "")),
                "physical_column": str(getattr(item, "physical_column", "")),
            }
            for item in (getattr(expression, "inputs", ()) or ())
        ],
        "semantic_context": _json_safe(
            getattr(expression, "semantic_context", {}) or {},
            field="expression.semantic_context",
        ),
        "determinism": str(getattr(expression, "determinism", "UNKNOWN")),
        "totality": str(getattr(expression, "totality", "UNKNOWN")),
    }


def build_execution_receipt_draft(
    *,
    bound: Any,
    decision: Any,
    tenant_id: str,
    user_identity: str,
    elapsed_ms: int,
    rows_returned: int,
    bytes_processed: int,
    columns: list[str] | None = None,
    chosen_source: Any = None,
    persona: Any = None,
    client_kind: str | None = None,
    cache_status: str | None = None,
    origin_receipt_id: Any = None,
    origin_evidence: Mapping[str, Any] | None = None,
    step_id: Any = None,
) -> ExecutionReceiptDraft:
    """Create one canonical, redacted receipt draft from a bound answer.

    The canonical bound request is retained as typed evidence, including
    resolved filter/measure values and parameters needed to reproduce the
    governed binding. Raw SQL, rewritten SQL, result rows, and connection
    credentials never enter the payload. Stable model/field IDs, security
    rule IDs, route evidence, and execution measurements remain available for
    governed audit.
    """
    model = getattr(bound, "model", None)
    logical = getattr(bound, "logical_query", None)
    model_id = _uuid_text(getattr(model, "id", None), field="model_id")
    project_id = _uuid_text(getattr(model, "project_id", None), field="project_id")
    receipt_step_id = _uuid_text(step_id or uuid.uuid4(), field="step_id")
    persona_uuid = _optional_uuid_text(getattr(persona, "id", None))
    protocol = str(getattr(logical, "protocol", ""))

    # COUNT(*) is a binder builtin, not a persisted Measure. Its request and
    # SELECT expression remain in the receipt; no catalogue UUID is invented.
    resolved_measures = [
        item for item in (getattr(bound, "resolved_measures", ()) or ())
        if not (
            getattr(item, "name", None) == "__row_count"
            and getattr(item, "id", None) is None
            and getattr(item, "source_column_id", None) is None
            and getattr(item, "default_agg", None) == "count"
        )
    ]
    resolved_dimensions = list(getattr(bound, "resolved_dimensions", ()) or ())
    # Bug-10385: a caption column is its owning dimension's declared display
    # column, projected after binding; it has no catalogue row of its own. It is
    # recorded with that provenance, and retrieval re-authorizes the owning
    # dimension (always projected alongside it), whose CLS covers the display column.
    caption_dims = [
        item for item in resolved_dimensions
        if getattr(item, "caption_of_dimension_id", None) is not None
    ]
    resolved_dimensions = [
        item for item in resolved_dimensions
        if getattr(item, "caption_of_dimension_id", None) is None
    ]
    # Bug-10328: a complex statement is served over the model relation; the
    # model fields it reads are the receipt's field evidence (the retrieval
    # column-security gate needs every one of them). Names the statement defines
    # itself (CTE columns, aliases such as ``rn``) are recorded as statement
    # names, not model fields.
    from src.rewrite.model_relation import complex_statement_fields

    complex_fields = complex_statement_fields(bound)
    if complex_fields is not None:
        def _row(item: Any) -> Any:
            return SimpleNamespace(**item) if isinstance(item, Mapping) else item

        known_measure_ids = {str(getattr(item, "id", "")) for item in resolved_measures}
        known_dimension_ids = {str(getattr(item, "id", "")) for item in resolved_dimensions}
        complex_dimensions, complex_measures = complex_fields
        resolved_measures.extend(
            _row(item) for item in complex_measures
            if str(getattr(_row(item), "id", "")) not in known_measure_ids
        )
        resolved_dimensions.extend(
            _row(item) for item in complex_dimensions
            if str(getattr(_row(item), "id", "")) not in known_dimension_ids
        )
    resolved_filter_dimensions = dict(
        getattr(bound, "resolved_filter_dimensions_by_name", {}) or {}
    )
    # Virtual levels live in the binder's persona-owned semantic lookup, not
    # necessarily its flat filter-only inventory. Reuse that bound namespace.
    resolved_filter_dimensions.update(
        getattr(bound, "resolved_dimensions_by_name", {}) or {}
    )
    # Include projected dimensions in the lookup as well: a WHERE predicate
    # can reference one of them, while hidden/filter-only dimensions are kept
    # in the separate map so they are not mistaken for projected output.
    resolved_filter_dimensions.update(
        {
            str(getattr(item, "name", "")): item
            for item in resolved_dimensions
            if getattr(item, "name", None)
        }
    )
    resolved_filter_dimensions_lower = {
        name.casefold(): item for name, item in resolved_filter_dimensions.items()
    }
    resolved_measure_filter_objects = [
        getattr(item, "measure", None)
        for item in (getattr(bound, "resolved_measure_filters", ()) or ())
        if getattr(item, "measure", None) is not None
    ]
    resolved_measure_objects = list(resolved_measures)
    resolved_measure_objects.extend(resolved_measure_filter_objects)
    unique_measure_objects: list[Any] = []
    seen_measure_ids: set[str] = set()
    for item in resolved_measure_objects:
        item_id = _uuid_text(getattr(item, "id", None), field="measure_id")
        if item_id in seen_measure_ids:
            continue
        seen_measure_ids.add(item_id)
        unique_measure_objects.append(item)
    measure_by_name = {
        str(getattr(item, "name", "")): item
        for item in unique_measure_objects
        if getattr(item, "name", None)
    }
    measure_by_name_lower = {
        name.casefold(): item for name, item in measure_by_name.items()
    }
    logical_filters = list(getattr(bound, "resolved_filters", ()) or ())
    request_measures = [
        str(item) for item in (getattr(logical, "requested_measures", ()) or ())
    ]
    request_dimensions = [
        str(item) for item in (getattr(logical, "requested_dimensions", ()) or ())
    ]
    filters = []
    filter_dimension_objects: list[Any] = []
    filter_measure_objects: list[Any] = []
    seen_filter_dimension_ids: set[str] = set()
    seen_filter_measure_ids: set[str] = set()
    for item in logical_filters:
        dimension_name = str(getattr(item, "dimension_name", ""))
        dimension = resolved_filter_dimensions.get(dimension_name)
        if dimension is None:
            dimension = resolved_filter_dimensions_lower.get(dimension_name.casefold())
        filter_record = {
            "dimension": dimension_name,
            "operator": str(getattr(item, "operator", "")),
            "value": _json_safe(getattr(item, "value", None), field="filter.value"),
            "like_escape": _id_or_none(getattr(item, "like_escape", None)),
        }
        if dimension is not None:
            dimension_id = _dimension_evidence(dimension)["id"]
            filter_record["dimension_id"] = dimension_id
            if dimension_id not in seen_filter_dimension_ids:
                seen_filter_dimension_ids.add(dimension_id)
                filter_dimension_objects.append(dimension)
        else:
            measure = measure_by_name.get(dimension_name) or measure_by_name_lower.get(
                dimension_name.casefold()
            )
            if measure is None and complex_fields is not None:
                filter_record["statement_name"] = True
                filters.append(filter_record)
                continue
            if measure is None:
                raise ValueError(
                    f"bound receipt filter {dimension_name!r} has no stable field identity"
                )
            measure_id = _uuid_text(getattr(measure, "id", None), field="filter_measure_id")
            filter_record["measure_id"] = measure_id
            if measure_id not in seen_filter_measure_ids:
                seen_filter_measure_ids.add(measure_id)
                filter_measure_objects.append(measure)
        filters.append(filter_record)
    measure_filters = [
        {
            "measure_id": str(getattr(item, "measure_id", "")),
            "operator": str(getattr(item, "operator", "")),
            "value": _json_safe(
                getattr(item, "value", None), field="measure_filter.value"
            ),
            "aggregation": str(getattr(item, "effective_aggregation", "")),
        }
        for item in (getattr(logical, "measure_filters", ()) or ())
    ]
    bound_measure_filter_by_id = {
        _uuid_text(getattr(item, "measure_id", None), field="measure_filter_id"): getattr(
            item, "measure", None
        )
        for item in (getattr(bound, "resolved_measure_filters", ()) or ())
        if getattr(item, "measure", None) is not None
    }
    for item in (getattr(logical, "measure_filters", ()) or ()):
        measure_id = _uuid_text(
            getattr(item, "measure_id", None), field="measure_filter_id"
        )
        measure = bound_measure_filter_by_id.get(measure_id)
        if measure is None:
            raise ValueError(
                f"bound receipt measure filter {measure_id!r} has no stable measure identity"
            )
        if measure_id not in seen_filter_measure_ids:
            seen_filter_measure_ids.add(measure_id)
            filter_measure_objects.append(measure)
    select_expressions = []
    for item in (getattr(logical, "select_expressions", ()) or ()):
        raw_inner_aggregates = getattr(item, "inner_aggregates", ()) or ()
        inner_aggregates: list[list[str]] = []
        inner_measure_refs: list[dict[str, Any]] = []
        for pair in raw_inner_aggregates:
            if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                raise ValueError(
                    "bound receipt select expression has invalid aggregate inputs"
                )
            field_name, aggregate = str(pair[0]), str(pair[1])
            inner_aggregates.append([field_name, aggregate])
            measure = measure_by_name.get(field_name) or measure_by_name_lower.get(
                field_name.casefold()
            )
            reference: dict[str, Any] = {
                "name": field_name,
                "aggregation": aggregate,
            }
            if measure is not None:
                reference["measure"] = _measure_evidence(measure)
            elif complex_fields is not None and field_name not in {"*", "1", "__row_count"}:
                reference["statement_name"] = True
            elif field_name not in {"*", "1", "__row_count"}:
                raise ValueError(
                    "bound receipt select expression input has no stable measure "
                    f"identity: {field_name!r}"
                )
            else:
                reference["literal"] = field_name
            inner_measure_refs.append(reference)

        inner_column = _id_or_none(getattr(item, "inner_column", None))
        inner_column_measure = None
        if inner_column is not None:
            inner_column_measure = measure_by_name.get(inner_column) or measure_by_name_lower.get(
                inner_column.casefold()
            )
        select_expressions.append(
            {
                "alias": _id_or_none(getattr(item, "alias", None)),
                "classification": str(getattr(item, "classification", "")),
                "aggregation": _id_or_none(getattr(item, "agg_function", None)),
                "inner_column": inner_column,
                "inner_column_measure": (
                    _measure_evidence(inner_column_measure)
                    if inner_column_measure is not None
                    else None
                ),
                "inner_literal": _id_or_none(getattr(item, "inner_literal", None)),
                "composable": bool(getattr(item, "composable", False)),
                "aggregate_functions": [
                    str(value)
                    for value in (getattr(item, "agg_functions", ()) or ())
                ],
                "quantile": _json_safe(
                    getattr(item, "quantile_meta", None),
                    field="select_expression.quantile_meta",
                ),
                "canonical_expression": str(getattr(item, "raw_text", "")),
                "expression_sha256": _expression_digest(
                    getattr(item, "raw_text", None)
                ),
                "inner_aggregates": inner_aggregates,
                "inner_measure_refs": inner_measure_refs,
            }
        )
    resolved_parameters = _json_safe(
        getattr(logical, "resolved_parameters", {}) or {},
        field="resolved_parameters",
    )

    # ``where_referenced_dimensions`` contains dimensions used only inside a
    # function-wrapped/unresolvable WHERE.  Their names remain useful display
    # evidence, but the retrieval gate needs stable IDs so a later CLS change
    # cannot be bypassed by omitting the projection.  Do not persist an
    # unverified name-only reference.
    where_dimension_names = sorted(
        str(item)
        for item in (getattr(bound, "where_referenced_dimensions", ()) or ())
    )
    where_dimension_ids: list[str] = []
    for name in where_dimension_names:
        dimension = resolved_filter_dimensions.get(name)
        if dimension is None:
            dimension = resolved_filter_dimensions_lower.get(name.casefold())
        if dimension is None:
            raise ValueError(
                f"bound receipt WHERE dimension {name!r} has no stable identity"
            )
        dimension_id = _dimension_evidence(dimension)["id"]
        where_dimension_ids.append(dimension_id)
        if dimension_id not in seen_filter_dimension_ids:
            seen_filter_dimension_ids.add(dimension_id)
            filter_dimension_objects.append(dimension)

    # Caption parents are already-selected governed keys, not full-model lookups.
    dimension_by_id = {str(getattr(item, "id", None)): item for item in resolved_dimensions}
    caption_projections = []
    for item in caption_dims:
        parent = dimension_by_id.get(str(item.caption_of_dimension_id))
        if parent is None:
            raise ValueError("bound receipt caption has no already-bound parent dimension")
        caption_projections.append({
            "dimension_id": _dimension_evidence(parent)["id"],
            "name": str(getattr(item, "name", "")),
            "display_column_id": _optional_uuid_text(getattr(item, "source_column_id", None)),
        })

    deployed_version_id = _optional_uuid_text(
        getattr(model, "deployed_version_id", None)
    )
    deployed_shape = getattr(bound, "deployed_shape", None)
    if deployed_version_id is None and isinstance(deployed_shape, Mapping):
        deployed_version_id = _optional_uuid_text(
            deployed_shape.get("deployed_version_id")
        )

    source_evidence = _source_evidence(chosen_source, decision)
    materialization_generation = _materialization_generation_evidence(decision)
    step_evidence = {
        "step_id": receipt_step_id,
        "kind": str(getattr(decision, "route_type", "source")),
        "status": "succeeded",
        "source_observation_ids": (
            [source_evidence["id"]] if source_evidence is not None else []
        ),
        "materialization_generation": materialization_generation,
    }

    payload: dict[str, Any] = {
        "schema_version": 1,
        "scope": {
            "tenant_id": str(tenant_id),
            "project_id": project_id,
            "model_id": model_id,
        },
        "binding": {
            "deployed_version_id": deployed_version_id,
            "deploy_epoch": getattr(model, "deploy_epoch", None),
            "measures": [_measure_evidence(item) for item in resolved_measures],
            "filter_measures": [
                _measure_evidence(item) for item in filter_measure_objects
            ],
            "dimensions": [_dimension_evidence(item) for item in resolved_dimensions],
            **({"caption_projections": caption_projections} if caption_projections else {}),
            "filter_dimensions": [
                _dimension_evidence(item) for item in filter_dimension_objects
                if str(getattr(item, "id", "")) not in {
                    str(getattr(projected, "id", ""))
                    for projected in resolved_dimensions
                }
            ],
            "grain": [str(item) for item in (getattr(logical, "grain", ()) or ())],
            "where_dimensions": sorted(
                str(item)
                for item in (getattr(bound, "where_referenced_dimensions", ()) or ())
            ),
            "where_dimension_ids": where_dimension_ids,
            "derived_expressions": [
                _derived_expression_evidence(item)
                for item in (getattr(bound, "bound_derived_expressions", ()) or ())
            ],
        },
        "security": {
            "persona_id": persona_uuid,
            "retained_result_scope": retained_result_scope_fingerprint(
                model=model, persona=persona,
                compiled=getattr(decision, "security_compiled", None),
                fact_group_id=getattr(logical, "composed_fact_group_id", None),
            ),
            "rule_ids": _security_rule_ids(decision),
            # The compiler's existing policy identity lets receipt retrieval
            # detect live RLS tightening without storing predicate SQL.
            "policy_hash": _id_or_none(
                getattr(getattr(decision, "security_compiled", None), "policy_hash", None)
            ),
            "default_filter_count": len(
                getattr(persona, "default_filters", None) or []
            ),
            "default_filter_dimensions": sorted(
                str(item)
                for item in (getattr(persona, "default_filters", {}) or {})
                if not str(item).startswith("@")
            ),
            "default_filters": _json_safe(
                getattr(persona, "default_filters", {}) or {},
                field="security.default_filters",
            ),
            "bypass_row_security": bool(
                getattr(persona, "bypass_row_security", False)
            ),
            "includes_hidden_columns": bool(
                getattr(persona, "includes_hidden_columns", False)
            ),
        },
        "request": {
            "protocol": protocol,
            "fingerprint": str(getattr(logical, "query_fingerprint", "")),
            "measure_names": request_measures,
            "dimension_names": request_dimensions,
            "filters": filters,
            "measure_filters": measure_filters,
            "select_expressions": select_expressions,
            "resolved_parameters": resolved_parameters,
            "has_unresolvable_where": bool(
                getattr(logical, "has_unresolvable_where", False)
            ),
            # Bug-10462: the receipt stores no SQL, so the persona complex-SQL
            # refusal needs this recorded fact to apply at receipt read.
            "has_complex_sql": bool(getattr(logical, "has_complex_sql", False)),
            "grain": [str(item) for item in (getattr(logical, "grain", ()) or ())],
            "order_by": [
                [str(item[0]), str(item[1])]
                for item in (getattr(logical, "order_by", ()) or ())
                if isinstance(item, (list, tuple)) and len(item) == 2
            ],
            "limit": getattr(logical, "limit", None),
            "offset": getattr(logical, "offset", None),
        },
        "route": {
            "type": str(getattr(decision, "route_type", "source")),
            "cache_status": str(cache_status) if cache_status else None,
            "origin_receipt_id": _optional_uuid_text(origin_receipt_id),
            "aggregate_id": _optional_uuid_text(
                getattr(decision, "aggregate_id", None)
            ),
            "pocket_id": _optional_uuid_text(getattr(decision, "pocket_id", None)),
            "reason_sha256": _reason_digest(getattr(decision, "reason", None)),
            "rewritten_query_sha256": _reason_digest(
                getattr(decision, "rewritten_query", None)
            ),
        },
        "observation": {
            "step": step_evidence,
            "elapsed_ms": int(elapsed_ms),
            "rows_returned": int(rows_returned),
            "bytes_processed": int(bytes_processed),
            "columns": [str(item) for item in (columns or [])],
            "source": source_evidence,
            "materialization_generation": materialization_generation,
            # A cache re-serve has no new source execution, but its receipt
            # must retain the original materialisation age and safe pipeline
            # step evidence instead of looking like a zero-duration live run.
            "origin": (
                _json_safe(dict(origin_evidence), field="observation.origin")
                if origin_evidence is not None
                else None
            ),
        },
    }
    if origin_evidence is not None and origin_evidence.get("kind") == "complex_sql":
        payload["binding"]["complex_parts_fingerprint"] = origin_evidence["binding_fingerprint"]
        payload["security"]["policy_hash"] = origin_evidence["policy_hash"]
        # This parent describes child scopes; it is not an unrestricted bound
        # model and must never claim one reusable retained-result scope.
        payload["security"]["retained_result_scope"] = None
    return ExecutionReceiptDraft(
        tenant_id=str(tenant_id),
        project_id=uuid.UUID(project_id),
        model_id=uuid.UUID(model_id),
        user_identity=str(user_identity),
        protocol=protocol,
        client_kind=str(client_kind) if client_kind else None,
        persona_id=uuid.UUID(persona_uuid) if persona_uuid else None,
        payload=payload,
    )


__all__ = [
    "build_execution_receipt_draft",
]
