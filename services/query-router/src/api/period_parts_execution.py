"""Execute a time comparison from governed parts when an accelerator can serve its cells (Bug-11028).

The statement's own route has already been chosen (the source, for every time
comparison). This module asks whether the report cells could be served by an
aggregate or a pocket, proves that the cells part and each member part are the
parts today's statement reads (``composition.period_parts``), proves that the
working area computes the source's result, and then answers the parts through
``_handle_execute`` and combines them with the one parts executor
(``complex_sql_split.answer_parts``). ``None`` at any step: the caller serves
today's statement from the source, as before. No step refuses a question
because an accelerator is missing or unsuitable.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

from fastapi import HTTPException

from shared.schemas.measure_kinds import is_time_variant

logger = logging.getLogger(__name__)


def _decline(reason: str) -> None:
    logger.info("time comparison answered at the source: %s", reason)

#: Keep a successful measurement of the working area's literal-only probes.
_WORKING_AREA_PROFILE: dict[str, str] | None = None


async def _working_area_connection() -> Any | None:
    """The working area as a connection with a measured behaviour profile."""
    global _WORKING_AREA_PROFILE
    from sqlalchemy import text

    from shared.connection_behaviour import (
        PROFILE_CONFIG_KEY,
        PROFILE_VERSION,
        normalise,
        probes_for,
    )
    from shared.db.runtime_workarea_contracts import session_factory_or_default

    results = _WORKING_AREA_PROFILE
    if results is None:
        factory = await session_factory_or_default(None)
        results = {}
        async with factory() as session:
            await session.execute(text("SET TRANSACTION READ ONLY"))
            for probe in probes_for("postgresql"):
                try:
                    async with session.begin_nested():
                        rows = (await session.execute(text(probe.sql))).mappings().all()
                    results[probe.key] = normalise([dict(row) for row in rows])
                except Exception as exc:  # noqa: BLE001 - recorded, never treated as a match
                    results[probe.key] = f"error:{type(exc).__name__}"
        if not any(value.startswith("error:") for value in results.values()):
            _WORKING_AREA_PROFILE = results
    return SimpleNamespace(
        id=None,
        config={PROFILE_CONFIG_KEY: {"version": PROFILE_VERSION, "results": results}},
    )


def _eligible(body: Any, bound: Any, decision: Any) -> bool:
    from src.rewrite.fact_grain_sql import selected_group_requires_exact_grain
    from src.rewrite.variant_date import statement_time_comparisons

    query = bound.logical_query
    return (
        decision.route_type == "source"
        and body.force_route is None
        and not body.caption_dimensions
        and not body.grouping_sets
        and not getattr(query, "drill_join_path_ids", None)
        and not getattr(query, "drill_detail_rows", False)
        and (getattr(query, "input_dialect", None) or "postgres") in ("postgres", "postgresql")
        and bool(statement_time_comparisons(bound))
        and not selected_group_requires_exact_grain(bound)
    )


def _measure_functions(bound: Any) -> dict[str, str]:
    """Each measure of the model (case-folded) and its own aggregation."""
    measures = getattr(getattr(bound, "deployed_shape", None), "measures", None) or []
    return {
        measure.name.casefold(): str(getattr(measure, "default_agg", "") or "").lower()
        for measure in measures
    }


def _comparison_bases(bound: Any) -> dict[str, str]:
    """Each time comparison of the statement (case-folded) and its base measure."""
    measures = getattr(getattr(bound, "deployed_shape", None), "measures", None) or []
    by_id = {str(getattr(measure, "id", "")): measure for measure in measures}
    bases = {}
    for measure in bound.resolved_measures or []:
        if not is_time_variant(measure):
            continue
        base = by_id.get(str(getattr(measure, "variant_of_measure_id", None)))
        if base is None:
            return {}
        bases[measure.name.casefold()] = base.name
    return bases


async def answer_time_comparison_in_parts(
    body: Any,
    preparation: Any,
    decision: Any,
    db: Any,
    *,
    principal: Any,
    current_user: Any,
    service_scope_verified: bool,
    persona_id: str | None,
    user_identity: str,
    tenant_id: str,
) -> Any | None:
    """The composed answer, or ``None`` to serve today's statement from the source."""
    import src.api.governed_query as governed_query
    import src.api.query_execution as query_execution
    import src.api.query_parameters as query_parameters
    import src.execution.dispatcher as dispatcher

    from src.api.governed_query import _effective_security_column_owners
    from shared.db.runtime_workarea import workarea_limits
    from src.composition.complex_sql_split import SplitPart, operand_limits
    from src.composition.period_parts import (
        PeriodPartsPlan,
        combine_is_exact,
        prove_cells,
        prove_members,
        write_cells_statement,
    )
    from src.ir.logical_query import raw_query_statement
    from src.rewrite.source_sql import _build_source_sql

    bound = preparation.bound
    persona = preparation.persona
    if getattr(decision, "route_type", None) != "source" or body.force_route is not None:
        return None

    prepared_parts = {}

    async def prepare(sql: str, force_route: str | None):
        part_body = body.model_copy(update={"raw_query": sql, "force_route": force_route, "row_limit": cap})
        query = query_parameters._parse(part_body)
        query.resolved_parameters = dict(body.resolved_parameters)
        # Generated parts have no LIMIT. Use the execution path's truncation probe.
        query_execution._apply_row_limit(query, cap)
        part = await governed_query._prepare_governed_query(
            query, part_body, db, principal=principal,
            persona_id=persona_id, persona=persona, user_identity=user_identity,
            tenant_id=tenant_id, current_user=current_user,
        )
        route = await governed_query._route_prepared_query(
            part, part_body, db, principal=principal,
            user_identity=user_identity, tenant_id=tenant_id,
        )
        prepared_parts[sql] = (part_body, part, route)
        return part, route

    try:
        if not _eligible(body, bound, decision):
            return _decline("not an eligible statement")
        composition = getattr(bound.source_evidence, "period_composition", None)
        if composition is None or not composition.members:
            return _decline("no period parts")
        limits = workarea_limits()
        max_result_rows = await dispatcher.model_result_max_rows(db, bound.model.id)
        _, share_rows, max_rows = operand_limits(limits, 1 + len(composition.members), max_result_rows)
        cap = min(share_rows, max_rows)
        bases = _comparison_bases(bound)
        cells = bases and write_cells_statement(
            bound.logical_query.raw_query, dialect="postgres", bases=bases,
            aggregations=_measure_functions(bound), lifted=composition.lifted, selected=composition.selected,
            statement=raw_query_statement(bound.logical_query),
        )
        if not cells:
            return _decline("the cells query cannot be written")
        cells_prepared, cells_route = await prepare(cells.sql, None)
        cells_invalidation = getattr(cells_route, "source_invalidation", None)
        if cells_route.route_type not in ("aggregate", "pocket") and cells_invalidation is None:
            return _decline(f"the cells are served by the {cells_route.route_type} ({cells_route.reason})")
        combine_sql = composition.combine()
        if not combine_sql or not combine_is_exact(combine_sql, composition):
            return _decline("the combine is not exact on every database")
        # Only the accelerated cells need a separate source-equivalence proof.
        # Their execution route renders the artifact, not the source projection.
        uncapped = replace(cells_prepared.bound.logical_query, limit=None)
        cells_sql = await _build_source_sql(
            replace(cells_prepared.bound, logical_query=uncapped), db,
            target_dialect=decision.target_dialect, canonical=True,
            security_column_owners=_effective_security_column_owners(
                cells_prepared.compiled_rls, cells_prepared.persona,
            ),
        )
        cell_columns = prove_cells(composition, cells, cells_sql)
        if cell_columns is None:
            return _decline("the cells query is not today's cells")
        members = []
        for member in composition.members.values():
            member_prepared, member_route = await prepare(member.model_sql, "source")
            rendered = member_prepared.bound.source_evidence.canonical_sql
            if member_route.route_type != "source" or not rendered or not prove_members(
                member.rows_sql, rendered, probe_limit=cap + 1,
            ):
                return _decline("a member query is not today's member list")
            members.append((
                SplitPart(sql=member.model_sql, output_names=member.fields,
                          aggregates=(None,) * len(member.fields)),
                member.relation,
            ))
        if not await _working_area_computes_like_source(bound, db, decision):
            return _decline("the working area does not compute like the source")
        if cells_invalidation is not None:
            # The verified saved cells would have made this comparison eligible
            # for composition. The original statement will now read all rows live.
            if decision.source_invalidation is None:
                decision.source_invalidation = cells_invalidation
                decision.reason = f"{decision.reason}. Stored result invalidated by a source update"
            return _decline("the comparison's saved cells were invalidated by a source update")
    except HTTPException as exc:
        logger.info("time comparison answered at the source: a part cannot be prepared (%s)", exc.detail)
        return None
    except Exception:  # noqa: BLE001 - any unproven step keeps today's statement
        logger.info("time comparison answered at the source: composition not proven", exc_info=True)
        return None

    plan = PeriodPartsPlan(
        cells=cells, cell_columns=cell_columns, members=tuple(members), combine_sql=combine_sql,
    )
    return await _execute_plan(
        plan, body, bound, db, prepared_parts=prepared_parts, limits=limits,
        max_result_rows=max_result_rows, principal=principal, current_user=current_user,
        service_scope_verified=service_scope_verified, persona_id=persona_id, persona=persona,
        user_identity=user_identity, tenant_id=tenant_id,
    )


async def _working_area_computes_like_source(bound: Any, db: Any, decision: Any) -> bool:
    """Constitution 4.14 and 4.17: the working area matches the source's
    measured text and NULL-order behaviour, with no uncovered text collation."""
    import shared.connection_scope as connection_scope
    import src.api.routed_execution as routed_execution

    from shared.connection_behaviour import NULLS, POCKET, TEXT, families_that_differ
    from src.routing.cross_connection_parity import own_collation_fields, text_fields_used

    source = await routed_execution._resolve_query_source(
        bound.model.id, db, bound=bound, decision=decision,
    )
    connection = await connection_scope.resolve_endpoint_connection(
        db, source, expected_project_id=bound.model.project_id,
    )
    differ = families_that_differ(
        connection, await _working_area_connection(), {TEXT, NULLS}, artifact_kind=POCKET,
    )
    if differ:
        logger.info("time comparison answered at the source: the working area differs (%s)", differ)
        return False
    return not await own_collation_fields(bound, text_fields_used(bound), db, connection)


async def _execute_plan(
    plan: Any, body: Any, bound: Any, db: Any, *, prepared_parts: dict, limits: Any,
    max_result_rows: int, principal: Any, current_user: Any,
    service_scope_verified: bool, persona_id: str | None, persona: Any,
    user_identity: str, tenant_id: str,
) -> Any | None:
    import shared.config.settings as settings
    import src.api.composite_execution as composite_execution
    import src.api.discover_members as discover_members
    import src.api.field_surface as field_surface
    import src.api.query_contracts as query_contracts
    import src.api.query_execution as query_execution
    import src.api.query_success_log as query_success_log
    import src.api.result_column_roles as result_column_roles
    import src.composition.composite_receipt as composite_receipt
    import src.execution.dispatcher as dispatcher
    import src.logging.query_logger as query_logger
    import src.semantic.output_measures as output_measures

    from src.composition.complex_sql_split import answer_parts
    from src.composition.period_parts import render_combine
    from src.ir.logical_query import ResultTooLargeError, RouteDecision
    from src.rewrite.period_operations import settle_period_members, unproven_counterpart_note

    child_usage: list = []
    child_receipts: list = []
    child_pocket_credits: tuple = ()

    async def run_part(sql: str, part_row_limit: int):
        nonlocal child_pocket_credits
        part_body, prepared, route = prepared_parts[sql]
        if part_row_limit != part_body.row_limit:
            # The work area budget changed after admission. Fall back to the parent.
            raise HTTPException(status_code=413, detail="Time comparison part limit changed")
        with query_logger.internal_split_execution() as traces, composite_receipt.capture_complex_child_receipts() as receipts:
            response = await query_execution._execute_prepared(
                part_body, db, user_identity, prepared, prepared.logical_query, part_row_limit,
                prepared_route=route,
                principal=principal, current_user=current_user,
                service_scope_verified=service_scope_verified, persona_id=persona_id,
                tenant_id=tenant_id,
            )
            pending_credits = query_logger.pending_split_pocket_credits()
        child_usage.append(traces[0] if len(traces) == 1 else None)
        child_receipts.append(receipts[0] if len(receipts) == 1 else None)
        child_pocket_credits += pending_credits
        return response

    model = bound.model
    try:
        async with asyncio.timeout(
            settings.get_settings().RUNTIME_WORKAREA_ADMITTED_REQUEST_COMPLETION_MARGIN_SECONDS
        ):
            answer = await answer_parts(
                (plan.cells, *(part for part, _relation in plan.members)), run_part,
                lambda relations, fetch: render_combine(plan, relations, fetch),
                prove=lambda _staged: True, output_names=None,
                tenant_id=tenant_id, project_id=model.project_id, model_id=model.id,
                row_limit=body.row_limit, limits=limits, max_result_rows=max_result_rows,
                statement_timeout_seconds=await dispatcher.statement_timeout_seconds(db, model.id),
            )
    except TimeoutError as exc:
        raise HTTPException(
            status_code=408,
            detail={"message": "The time comparison exceeded the request timeout.", "error_type": "timeout"},
        ) from exc
    except ResultTooLargeError as exc:
        raise composite_execution._map_composite_execution_error(exc) from exc
    if answer is None:
        return None

    parts = answer.part_responses
    evidence = query_contracts._composite_part_evidence(parts)
    note = unproven_counterpart_note(answer.rows, answer.columns)
    rows, columns = settle_period_members(answer.rows, answer.columns)
    cells_part = parts[0]
    served = (
        f"aggregate {cells_part.aggregate_id}" if cells_part.route_type == "aggregate" and cells_part.aggregate_id
        else f"pocket {cells_part.pocket_id}" if cells_part.route_type == "pocket" and cells_part.pocket_id
        else cells_part.route_type
    )
    reason = (
        f"time comparison answered from {len(parts)} governed part(s): "
        f"report values from {served}, periods from the source"
    )
    if note:
        reason = f"{reason}. {note}"
    rule_ids = sorted({rule for part in parts for rule in part.security_rules_applied})
    decision = RouteDecision(
        route_type="composite", rewritten_query=answer.outer_sql, reason=reason,
        security_rules_applied=[{"rule_id": rule_id} for rule_id in rule_ids],
        comparison_unavailable=bool(note),
    )
    await query_logger.accept_split_pocket_credits(db, child_pocket_credits)
    await query_success_log.record_query_success(
        db, bound=bound, decision=decision, elapsed_ms=answer.elapsed_ms,
        rows_returned=len(rows), bytes_processed=sum(part.bytes_processed for part in parts),
        user_identity=user_identity, tenant_id=tenant_id, persona=persona,
        client_kind=body.client_kind, log_miss=False, columns=columns,
        account_source_bytes=False, parent_usage=tuple(child_usage),
        complex_parts=(parts, tuple(child_receipts)),
    )
    column_roles, period_types = result_column_roles.execute_column_roles_and_period_types(bound, columns)
    dimension_types = await result_column_roles._execute_dimension_types(bound, columns, db)
    caption_columns = discover_members._execute_caption_columns(bound, columns, rows, body.caption_dimensions)
    result = query_contracts.ExecuteResponse(
        rows=rows, columns=columns,
        bound_field_ids=field_surface._ai_bound_field_ids(bound),
        bound_source_columns=field_surface._ai_bound_source_columns(bound),
        route_type="composite", reason=reason,
        aggregate_id=cells_part.aggregate_id, pocket_id=cells_part.pocket_id,
        execution_ms=answer.elapsed_ms,
        bytes_processed=sum(part.bytes_processed for part in parts),
        rows_returned=len(rows), truncated=answer.truncated, row_limit=body.row_limit,
        comparison_unavailable=bool(note),
        routed_sql=answer.outer_sql, security_rules_applied=rule_ids,
        part_receipt_ids=[str(part.receipt_id) for part in parts if part.receipt_id],
        receipt_id=decision.receipt_id,
        caption_columns=caption_columns,
        column_types=dimension_types | period_types,
        output_measures=output_measures.measures_for_result(output_measures.bound_output_measures(bound), columns),
        column_roles=column_roles,
        **evidence,
    )
    result._period_cells_route = cells_part.route_type
    return result
