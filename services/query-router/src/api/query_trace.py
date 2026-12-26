"""Build the explain response trace from governed planning evidence."""
from __future__ import annotations

import uuid as _owner_uuid
from typing import Any, Optional

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

import shared.connection_scope as _owner_shared_connection_scope
import src.api.routed_execution as routed_execution
from shared.db.models import DataSource, DataTarget
from src.api.query_contracts import (
    AggregateUsedInfo,
    ExecuteRequest,
    PipelineTrace,
    PocketUsedInfo,
    TargetSystemInfo,
    TraceStep,
)
from src.ir.logical_query import BoundQuery, LogicalQuery, RouteDecision


async def _build_trace(
    body: ExecuteRequest,
    logical_query: LogicalQuery,
    bound: BoundQuery,
    decision: RouteDecision,
    db: AsyncSession,
    executed: bool,
    chosen_source: DataSource | DataTarget | None = None,
) -> PipelineTrace:
    """Assemble the structured pipeline trace returned to the UI.

    ``chosen_source``: the DataSource or DataTarget the executor ran
    against. For aggregate/pocket routes this is a DataTarget; for
    source routes it's a DataSource.
    """
    steps: list[TraceStep] = []

    # 1. Parser
    parser_data: dict[str, Any] = {
        "protocol": body.protocol,
        "measures": logical_query.requested_measures,
        "dimensions": logical_query.requested_dimensions,
        "grain": logical_query.grain,
        "from_tables": logical_query.from_tables,
        "filter_count": len(logical_query.filters),
        "limit": logical_query.limit,
        "select_star": logical_query.select_star,
        "has_complex_sql": logical_query.has_complex_sql,
        "fingerprint": logical_query.query_fingerprint[:16],
    }
    if body.dialect:
        parser_data["input_dialect"] = body.dialect
    parser_status = "warn" if logical_query.syntax_warnings else "ok"
    parser_detail = (
        f"Parsed {body.protocol.upper()} query into the logical IR. "
        f"{len(logical_query.requested_measures)} measure(s), "
        f"{len(logical_query.requested_dimensions)} dimension(s), "
        f"{len(logical_query.filters)} filter(s)."
    )
    if logical_query.syntax_warnings:
        parser_detail += " Warnings: " + "; ".join(logical_query.syntax_warnings)
    steps.append(
        TraceStep(
            stage="parser",
            title="Parse SQL → IR",
            detail=parser_detail,
            status=parser_status,
            data=parser_data,
        )
    )

    # 2. Binder
    steps.append(
        TraceStep(
            stage="binder",
            title="Bind to semantic model",
            detail=(
                f"Resolved {len(bound.resolved_measures)} measure(s) and "
                f"{len(bound.resolved_dimensions)} dimension(s) against model "
                f"'{bound.model.display_name or bound.model.slug}'."
            ),
            status="ok",
            data={
                "model": bound.model.display_name or bound.model.slug,
                "measures": [m.name for m in bound.resolved_measures],
                "dimensions": [d.name for d in bound.resolved_dimensions],
                "passthrough": bound.has_passthrough_expressions,
            },
        )
    )

    # 3. Router
    router_status = "ok"
    if decision.route_type == "aggregate":
        router_title = "Route → aggregate"
    elif decision.route_type == "pocket":
        router_title = "Route → pocket"
    else:
        router_title = "Route → source"
    # F-004-11: surface the per-candidate skip reasons in the trace step data
    # so a modeler can see WHY a query did not hit an aggregate or pocket.
    # These were previously computed (AggregateSkipReason / PocketSkipReason)
    # and written only to the write-only RouteLog / a 64-char-truncated
    # miss_reason — never reaching the /explain drawer. ``aggregate_skipped_reasons``
    # is deduplicated for readability; the raw reasons remain on the decision.
    router_data: dict[str, Any] = {
        "route_type": decision.route_type,
        "aggregate_id": decision.aggregate_id,
        "pocket_id": decision.pocket_id,
    }
    _agg_skips = getattr(decision, "aggregate_skipped_reasons", None)
    if _agg_skips:
        router_data["aggregate_skipped_reasons"] = sorted(set(_agg_skips))
    _pocket_skip = getattr(decision, "pocket_skipped_reason", None)
    if _pocket_skip:
        router_data["pocket_skipped_reason"] = _pocket_skip
    steps.append(
        TraceStep(
            stage="router",
            title=router_title,
            detail=decision.reason,
            status=router_status,
            data=router_data,
        )
    )

    # 4. Rewriter
    if decision.route_type == "aggregate" and decision.aggregate_id:
        rewriter_target = f"aggregate table {decision.aggregate_id}"
    elif decision.route_type == "pocket" and decision.pocket_id:
        rewriter_target = f"pocket table {decision.pocket_id}"
    else:
        rewriter_target = "source tables"
    steps.append(
        TraceStep(
            stage="rewriter",
            title=f"Rewrite for {rewriter_target.split(' ')[0]}",
            detail=f"Generated SQL targeting {rewriter_target}.",
            status="ok",
            data={"rewritten_sql": decision.rewritten_query},
        )
    )

    # 5. Executor — only present when we actually ran the query
    if executed:
        steps.append(
            TraceStep(
                stage="executor",
                title="Execute on source system",
                detail="Sent the rewritten SQL to the underlying connection and streamed the rows back.",
                status="ok",
                data={},
            )
        )

    # Target system info — use the source the executor actually ran
    # against, or fall back to a best-effort resolution for
    # explain/validate paths. CR-002 Finding 7: the old .limit(1)
    # lookup could disagree with the executor on multi-source models.
    target_system: Optional[TargetSystemInfo] = None
    src: DataSource | DataTarget | None = chosen_source
    if src is None and not executed:
        try:
            src = await routed_execution._resolve_query_source(bound.model.id, db, bound=bound)
        except HTTPException:
            src = None
    if src is not None:
        # Bug-5325 fail-closed: this is metadata-only (no SQL is executed
        # here), but resolve through the shared guard so a cross-project row
        # never surfaces another project's connection details even in trace.
        try:
            conn = await _owner_shared_connection_scope.resolve_endpoint_connection(
                db, src, expected_project_id=bound.model.project_id
            )
        except ValueError:
            conn = None
        location = ""
        if isinstance(src.config, dict):
            location = (
                src.config.get("schema")
                or src.config.get("dataset")
                or src.config.get("database")
                or ""
            )
        fallback_type = getattr(src, "source_type", None) or getattr(src, "target_type", None) or ""
        executed_kind = getattr(decision, "executed_source_kind", None) if executed else None
        if not isinstance(executed_kind, str):
            executed_kind = None
        target_system = TargetSystemInfo(
            name=src.display_name,
            type=executed_kind or (conn.connection_type if conn else fallback_type),
            location=str(location) if location else None,
        )

    # Aggregate-used info — load the matched aggregate definition for tooltip
    aggregate_used: Optional[AggregateUsedInfo] = None
    pocket_used: Optional[PocketUsedInfo] = None
    if decision.route_type == "aggregate" and decision.aggregate_id:
        from shared.db.models import AggregateDefinition

        agg = await db.get(AggregateDefinition, decision.aggregate_id)
        if agg is not None:
            aggregate_used = AggregateUsedInfo(
                id=str(agg.id),
                physical_table_name=agg.physical_table_name,
                grain=list(agg.grain or []),
                creation_reason=agg.creation_reason,
                status=agg.status,
            )
    elif decision.route_type == "pocket" and decision.pocket_id:
        from shared.db.models import PocketDefinition

        try:
            pocket_uuid = _owner_uuid.UUID(str(decision.pocket_id))
        except (TypeError, ValueError):
            pocket_uuid = None
        pocket = await db.get(PocketDefinition, pocket_uuid) if pocket_uuid else None
        if pocket is not None:
            pocket_used = PocketUsedInfo(
                id=str(pocket.id),
                physical_table_name=pocket.physical_table_name,
                status=pocket.status,
                refresh_policy=pocket.refresh_policy,
            )

    return PipelineTrace(
        steps=steps,
        target_system=target_system,
        aggregate_used=aggregate_used,
        pocket_used=pocket_used,
    )
