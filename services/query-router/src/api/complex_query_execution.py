"""Plan and execute complex queries made of governed model queries."""
from __future__ import annotations

import asyncio
import uuid as _owner_uuid
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

import shared.config.settings as _owner_config_settings
import src.api.query_contracts as _owner_api_query_contracts
import src.api.query_success_log as query_success_log
import src.composition.composite_receipt as _owner_composition_composite_receipt
import src.ir.logical_query as _owner_ir_logical_query
import src.logging.query_logger as _owner_logging_query_logger
from shared.auth.middleware import CurrentUser
from shared.db.models import Model
from src.api.composite_execution import (
    _comparison_unavailable, _composite_reason, _map_composite_execution_error,
)
from src.api.query_contracts import ExecuteRequest, ExecuteResponse
from src.execution.dispatcher import model_result_max_rows, statement_timeout_seconds
from src.ir.logical_query import LogicalQuery, ResultTooLargeError
from src.logging.query_logger import accept_split_pocket_credits, pending_split_pocket_credits
from src.logging.usage_trace import BoundUsageTrace
from src.security import Principal
from src.semantic.output_measures import carry_outer_projections, measures_for_result


def _complex_split_enabled(body: ExecuteRequest) -> bool:
    return body.force_route is None and not body.caption_dimensions and not body.grouping_sets


def _complex_sql_plan(
    body: ExecuteRequest, logical_query: LogicalQuery, model: Any,
    admitted_relations: tuple[tuple[str, ...], ...] | None,
):
    """One read-only decomposition decision for both execute and explain.

    ``admitted_relations`` are the binder's admitted model relations for this
    statement; ``None`` means admission refused it, so it is not split.
    """
    from src.composition.complex_sql_split import plan_complex_split

    if not _complex_split_enabled(body) or admitted_relations is None:
        return None
    return plan_complex_split(
        logical_query.raw_query, logical_query.input_dialect or "postgres",
        getattr(model, "slug", "") or "", statement=_owner_ir_logical_query.raw_query_statement(logical_query),
        admitted_relations=admitted_relations,
    )


async def _admitted_model_relations(
    logical_query: LogicalQuery, model: Any, db: AsyncSession,
) -> tuple[tuple[str, ...], ...] | None:
    """The binder's admission of this statement's model relations.

    Parts are generated child statements over the model, so the caller's FROM
    identities are admitted before any part replaces them (as for composed
    SQL). ``None``: admission refused, and the one-statement path binds the
    statement and reports that refusal itself.
    """
    from src.semantic.binder import bind_model_relations
    from src.semantic.snapshot_resolver import resolve_deployed_shape

    try:
        admitted, _ = await bind_model_relations(
            logical_query, model, await resolve_deployed_shape(model, db), db,
        )
    except _owner_ir_logical_query.SemanticBindingError:
        return None
    return admitted.admitted_model_relations


async def _execute_complex_in_parts(
    body: ExecuteRequest,
    logical_query: LogicalQuery,
    db: AsyncSession,
    *,
    user_identity: str,
    principal: Principal | None,
    current_user: CurrentUser | None,
    service_scope_verified: bool,
    persona_id: str | None,
    persona: Any | None,
    tenant_id: str,
) -> ExecuteResponse | None:
    """Bug-11575 (owner ruling 2026-10-17): answer complex SQL from governed parts.

    Each model read is answered by this handler as a query of its own (working
    table, aggregate, pocket or source; persona, CLS and RLS apply), staged in
    a request working table, and the rest of the statement runs over the parts
    in the working area. ``None`` answers the statement at the source as one
    statement: it cannot be split, a part exceeds its share, or the working
    area cannot take it. Spec: work/issue-group-16-complex-sql-split-spec.md.
    """
    import src.api.query_execution as query_execution

    from collections import Counter

    from src.composition.complex_sql_split import answer_in_parts

    if not _complex_split_enabled(body):
        return None
    try:
        model = await db.get(Model, _owner_uuid.UUID(str(body.model_id)))
    except (ValueError, TypeError):
        return None
    if model is None:
        return None
    plan = _complex_sql_plan(
        body, logical_query, model, await _admitted_model_relations(logical_query, model, db),
    )
    if plan is None:
        return None

    child_usage: list[BoundUsageTrace | None] = []
    child_receipts = []
    child_pocket_credits = ()

    async def run_part(sql: str, part_row_limit: int) -> ExecuteResponse:
        nonlocal child_pocket_credits
        part_body = body.model_copy(update={"raw_query": sql, "row_limit": part_row_limit})
        with _owner_logging_query_logger.internal_split_execution() as traces, _owner_composition_composite_receipt.capture_complex_child_receipts() as receipts:
            response = await query_execution._handle_execute(
                part_body, db, user_identity,
                principal=principal, current_user=current_user,
                service_scope_verified=service_scope_verified, persona_id=persona_id,
                persona=persona, tenant_id=tenant_id,
            )
            pending_credits = pending_split_pocket_credits()
        child_usage.append(traces[0] if len(traces) == 1 else None)
        child_receipts.append(receipts[0] if len(receipts) == 1 else None)
        child_pocket_credits += pending_credits
        return response

    try:
        async with asyncio.timeout(
            _owner_config_settings.get_settings().RUNTIME_WORKAREA_ADMITTED_REQUEST_COMPLETION_MARGIN_SECONDS
        ):
            answer = await answer_in_parts(
                plan, run_part, tenant_id=tenant_id, project_id=model.project_id,
                model_id=model.id, row_limit=body.row_limit,
                max_result_rows=await model_result_max_rows(db, model.id),
                statement_timeout_seconds=await statement_timeout_seconds(db, model.id),
            )
    except TimeoutError as exc:
        raise HTTPException(
            status_code=status.HTTP_408_REQUEST_TIMEOUT,
            detail={"message": "The complex query exceeded the request timeout.",
                    "error_type": "timeout"},
        ) from exc
    except HTTPException:
        raise
    except ResultTooLargeError as exc:
        raise _map_composite_execution_error(exc) from exc
    if answer is None:
        return None
    parts = answer.part_responses
    evidence = _owner_api_query_contracts._composite_part_evidence(parts)
    output_measures = None
    column_types = {}
    if plan.has_single_model_read:
        part = parts[0]
        # Staging has already proved that the part returned every declared
        # column in order. The outer SQL reads the staged declaration labels.
        staged_columns = list(zip(plan.parts[0].output_names, part.columns, strict=True))
        if part.output_measures is not None:
            staged_measures = {
                declared: part.output_measures[returned]
                for declared, returned in staged_columns if returned in part.output_measures
            }
            output_measures = measures_for_result(carry_outer_projections(
                plan.statement, plan.part_nodes[0], staged_measures, dialect=plan.dialect,
            ), answer.columns)
        if part.column_types:
            staged_types = {
                declared: part.column_types[returned]
                for declared, returned in staged_columns if returned in part.column_types
            }
            projected_types = carry_outer_projections(
                plan.statement, plan.part_nodes[0], staged_types, dialect=plan.dialect,
            ) or {}
            result_labels = Counter(answer.columns)
            column_types = {
                name: data_type for name, data_type in projected_types.items()
                if result_labels[name] == 1
            }
    field_ids = None if any(part.bound_field_ids is None for part in parts) else sorted({
        field_id for part in parts for field_id in (part.bound_field_ids or [])
    })
    source_columns = None if any(part.bound_source_columns is None for part in parts) else [
        column for part in parts for column in (part.bound_source_columns or [])
    ]
    part_routes = ", ".join(part.route_type for part in parts)
    reason = _composite_reason(
        parts, reason=f"complex SQL answered from {len(parts)} governed part(s): {part_routes}",
    )
    child_rule_ids = sorted({rule for part in parts for rule in part.security_rules_applied})
    # The answer's own observation and receipt, recorded like the $KPIs and
    # Named Query answers (a minimal bound query and a tagged decision); each
    # part already has its own governed receipt.
    decision = _owner_ir_logical_query.RouteDecision(
        route_type="composite", rewritten_query=answer.outer_sql, reason=reason,
        security_rules_applied=[{"rule_id": rule_id} for rule_id in child_rule_ids],
        comparison_unavailable=_comparison_unavailable(parts),
    )
    # Credit physical pocket reads only after all child reads and the outer
    # working-area operation have produced an accepted answer. The logger
    # transfers nested credits to an enclosing split context when present.
    await accept_split_pocket_credits(db, child_pocket_credits)
    await query_success_log.record_query_success(
        db,
        bound=_owner_ir_logical_query.BoundQuery(
            logical_query=logical_query, model=model, resolved_measures=[],
            resolved_dimensions=[], resolved_filters=[],
        ),
        decision=decision, elapsed_ms=answer.elapsed_ms, rows_returned=len(answer.rows),
        bytes_processed=sum(part.bytes_processed for part in parts),
        user_identity=user_identity, tenant_id=tenant_id, persona=persona,
        client_kind=body.client_kind, log_miss=False, columns=answer.columns,
        account_source_bytes=False,
        parent_usage=tuple(child_usage),
        complex_parts=(parts, tuple(child_receipts)),
    )
    return ExecuteResponse(
        rows=answer.rows, columns=answer.columns,
        output_measures=output_measures,
        column_types=column_types,
        bound_field_ids=field_ids, bound_source_columns=source_columns,
        route_type="composite",
        reason=reason,
        aggregate_id=None,
        execution_ms=answer.elapsed_ms,
        bytes_processed=sum(part.bytes_processed for part in parts),
        rows_returned=len(answer.rows),
        truncated=answer.truncated, row_limit=body.row_limit,
        comparison_unavailable=decision.comparison_unavailable,
        routed_sql=answer.outer_sql,
        security_rules_applied=child_rule_ids,
        part_receipt_ids=[str(part.receipt_id) for part in parts if part.receipt_id],
        receipt_id=decision.receipt_id,
        **evidence,
    )
