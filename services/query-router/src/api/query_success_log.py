"""Record success receipts, query logs and optimizer observations."""
from __future__ import annotations

import uuid as _owner_uuid
from typing import Any, Optional

from sqlalchemy.ext.asyncio import AsyncSession

import shared.audit.logger as audit_logger
import shared.db.runtime as db_runtime
import shared.metrics as _owner_shared_metrics
import shared.query_log_client_kinds as shared_query_log_client_kinds
import src.api.cached_result_origin as cached_result_origin
import src.api.query_failure_log as _owner_api_query_failure_log
import src.ir.logical_query as _owner_ir_logical_query
import src.logging.query_logger as _owner_logging_query_logger
import src.receipts as _owner_src_receipts
from shared.fingerprint_saving import CACHE_HIT_STATUS
from src.api.query_contracts import DeferredExecutionEvidence, ExecuteResponse
from src.composition.composite_receipt import (
    build_complex_parent_origin,
    observe_complex_child_receipt,
)
from src.ir.logical_query import RouteDecision
from src.logging.query_logger import capture_split_usage, is_internal_split_execution
from src.logging.usage_trace import BoundUsageTrace
from src.security import CompiledPredicate


async def record_query_success(
    db: AsyncSession,
    *,
    bound,
    decision: RouteDecision,
    elapsed_ms: int,
    rows_returned: int,
    bytes_processed: int,
    user_identity: str,
    tenant_id: str,
    persona=None,
    client_kind: Optional[str] = None,
    log_miss: bool = True,
    cache_status: Optional[str] = None,
    named_query_id: _owner_uuid.UUID | None = None,
    named_query_fallback_reason: str | None = None,
    columns: Optional[list[str]] = None,
    chosen_source: Any = None,
    origin_receipt_id: Any = None,
    origin_evidence: Optional[dict[str, Any]] = None,
    account_source_bytes: bool = True,
    parent_usage: tuple[BoundUsageTrace | None, ...] | None = None,
    complex_parts: tuple | None = None,
) -> Optional[str]:
    """Persist QueryLog + miss log, emit Prometheus counters, the query
    audit log line, and the platform audit record for one successful
    query execution.

    F-030-01: extracted from ``_handle_execute`` step 5 so the query
    surfaces /execute, /headless/query and /plugin/execute run the
    identical observation block — headless/plugin used to skip it
    entirely, leaving those workloads invisible to telemetry, audit and
    the optimizer's miss analysis.

    NOTE: ``/discover`` (member discovery) is NOT routed through this
    function — ``_handle_discover_members`` writes its own QueryLog row
    and ``[SOURCE_AUDIT]`` line but intentionally emits no Prometheus
    metrics, no ``query.execute`` platform audit record and no miss log
    (member discovery is metadata-shaped traffic, not an analytical
    query; counting it would skew model-usage metrics and the
    optimizer's miss analysis).

    Identity is JWT-derived (CR-002 Finding 1), never client-supplied.
    A parent summary sets ``account_source_bytes=False`` when its children
    already charged the physical reads. Receipt and QueryLog evidence retain
    the total bytes; only the physical source-byte counter is suppressed.
    """
    step_id = str(_owner_uuid.uuid4())
    # RULE (owner decision, Bug-11321): the execution receipt is an INTERNAL
    # LOG. Writing it is best effort. It must never be a condition of any
    # function: the answer is returned, and the query log, the audit record
    # and the usage figures below are written, whether or not the receipt was.
    # Do not raise from this block and do not make later code require a
    # receipt identifier.
    receipt = None
    try:
        if complex_parts is not None:
            origin_evidence = build_complex_parent_origin(
                parts=complex_parts[0], observations=complex_parts[1], model=bound.model,
                tenant_id=tenant_id, user_identity=user_identity,
                protocol=bound.logical_query.protocol, client_kind=client_kind,
                persona=persona, columns=columns or [],
            )
        receipt_draft = _owner_src_receipts.build_execution_receipt_draft(
            bound=bound,
            decision=decision,
            tenant_id=tenant_id,
            user_identity=user_identity,
            elapsed_ms=elapsed_ms,
            rows_returned=rows_returned,
            bytes_processed=bytes_processed,
            columns=columns,
            chosen_source=chosen_source,
            persona=persona,
            client_kind=client_kind,
            cache_status=cache_status,
            origin_receipt_id=origin_receipt_id,
            origin_evidence=origin_evidence,
            step_id=step_id,
        )
        receipt = await db_runtime.write_execution_receipt(draft=receipt_draft)
    except Exception:  # noqa: BLE001 - an internal log never fails the answer
        _owner_api_query_failure_log.logger.warning(
            "Execution receipt was not recorded; the answer is returned without it",
            exc_info=True,
        )
    await _record_success_telemetry(
        db,
        receipt=receipt,
        step_id=step_id,
        bound=bound,
        decision=decision,
        elapsed_ms=elapsed_ms,
        rows_returned=rows_returned,
        bytes_processed=bytes_processed,
        user_identity=user_identity,
        tenant_id=tenant_id,
        persona=persona,
        client_kind=client_kind,
        log_miss=log_miss,
        cache_status=cache_status,
        named_query_id=named_query_id,
        named_query_fallback_reason=named_query_fallback_reason,
        account_source_bytes=account_source_bytes,
        parent_usage=parent_usage,
    )
    return str(receipt.receipt_id) if receipt is not None else None


async def _record_success_telemetry(
    db: AsyncSession,
    *,
    receipt: Any,
    step_id: str,
    bound,
    decision: RouteDecision,
    elapsed_ms: int,
    rows_returned: int,
    bytes_processed: int,
    user_identity: str,
    tenant_id: str,
    persona=None,
    client_kind: Optional[str] = None,
    log_miss: bool = True,
    cache_status: Optional[str] = None,
    named_query_id: _owner_uuid.UUID | None = None,
    named_query_fallback_reason: str | None = None,
    account_source_bytes: bool = True,
    log_id: _owner_uuid.UUID | None = None,
    parent_log_id: _owner_uuid.UUID | None = None,
    parent_usage: tuple[BoundUsageTrace | None, ...] | None = None,
) -> None:
    """Emit the successful-query tail. ``receipt`` is None when the internal
    log could not be written; everything here is recorded all the same."""
    persona_uuid = persona.id if persona is not None else None
    decision.receipt_id = str(receipt.receipt_id) if receipt is not None else None
    decision.step_id = step_id
    if parent_log_id is None:
        capture_split_usage(bound, decision, tenant_id)
        try:
            observe_complex_child_receipt(receipt)
        except Exception:  # noqa: BLE001 - audit provenance never gates the answer
            observe_complex_child_receipt(None)
            _owner_api_query_failure_log.logger.warning("Complex child receipt provenance was unavailable", exc_info=True)
    query_log = await _owner_logging_query_logger.log_query(
        db=db,
        bound_query=bound,
        decision=decision,
        execution_ms=elapsed_ms,
        rows_returned=rows_returned,
        bytes_processed=bytes_processed,
        user_identity=user_identity,
        persona_id=persona_uuid,
        client_kind=client_kind,
        cache_status=cache_status,
        named_query_id=named_query_id,
        named_query_fallback_reason=named_query_fallback_reason,
        log_id=log_id,
        parent_log_id=parent_log_id,
        parent_usage=parent_usage,
        tenant_id=tenant_id,
        persona=persona,
    )
    model = bound.model.display_name
    project = getattr(bound.model, "project", None)
    project_name = getattr(project, "display_name", "") if project else ""
    if account_source_bytes:
        _owner_shared_metrics.MODEL_BYTES_PROCESSED.labels(
            tenant=tenant_id,
            project=project_name,
            model_name=model,
        ).inc(bytes_processed)
    if not is_internal_split_execution() and (
        decision.route_type != "composite" or log_id is None
    ):
        _owner_shared_metrics.QUERY_ROUTED_COUNT.labels(routed_to=decision.route_type).inc()
        _owner_shared_metrics.MODEL_QUERY_COUNT.labels(
            tenant=tenant_id,
            project=project_name,
            model_name=model,
            protocol=bound.logical_query.protocol,
            route_type=decision.route_type,
        ).inc()
        _owner_shared_metrics.MODEL_QUERY_DURATION.labels(
            tenant=tenant_id,
            project=project_name,
            model_name=model,
        ).observe(elapsed_ms / 1000)
        _owner_shared_metrics.MODEL_ROWS_RETURNED.labels(
            tenant=tenant_id,
            project=project_name,
            model_name=model,
        ).inc(rows_returned)
    _owner_api_query_failure_log._query_audit_logger.info(
        "query_executed",
        extra={
            "user_email": user_identity,
            "tenant_id": tenant_id,
            "model_id": str(bound.model.id),
            "model_name": bound.model.display_name,
            "route_type": decision.route_type,
            "duration_ms": elapsed_ms,
            "row_count": rows_returned,
            "query_fingerprint": bound.logical_query.query_fingerprint[:16],
            "protocol": bound.logical_query.protocol,
        },
    )
    await audit_logger.audit(
        db,
        action="query.execute",
        severity="info",
        actor_email=user_identity,
        target_type="model",
        target_id=bound.model.id,
        target_name=bound.model.display_name,
        detail={
            "route_type": decision.route_type,
            "duration_ms": elapsed_ms,
            "row_count": rows_returned,
            "protocol": bound.logical_query.protocol,
        },
    )

    # A cache HIT served from a previously source-routed result is NOT a new
    # miss (the source execution already ran and logged its miss when the row
    # was first cached); ``log_miss=False`` suppresses a spurious miss row on
    # the cache-hit path (F-030-03) without re-classifying the route.
    if (
        log_miss
        and decision.route_type == "source"
        and shared_query_log_client_kinds.is_optimizer_workload(
            client_kind=client_kind,
            route_type=decision.route_type,
        )
    ):
        try:
            await _owner_logging_query_logger.log_query_miss(
                db,
                bound,
                counted_miss_reason(decision),
                persona_id=persona_uuid,
                required_grain=getattr(decision, "required_grain", None),
                observed_at=query_log.created_at,
                query_log_id=query_log.id,
            )
        except Exception:
            _owner_api_query_failure_log.logger.warning(
                "Bug-6726: miss-log telemetry failed (swallowed); "
                "query result is unaffected",
                exc_info=True,
            )


def counted_miss_reason(decision: Any) -> str:
    """The reason a counted miss stores for a source decision.

    The route's declared codes when it recorded any: the aggregate codes as
    ``aggregate_skip:<code>,...``, otherwise the pocket's code as
    ``pocket_skip:<code>``. A pocket population refusal is the pocket
    optimizer's evidence and wins. The prose ``reason`` is stored only when
    the route recorded no code.
    """
    pocket_skipped = getattr(decision, "pocket_skipped_reason", None)
    if pocket_skipped == "join_population_mismatch":
        return "pocket_skip:join_population_mismatch"
    aggregate_skipped = getattr(decision, "aggregate_skipped_reasons", None)
    if aggregate_skipped:
        return "aggregate_skip:" + ",".join(sorted(set(aggregate_skipped)))
    if pocket_skipped:
        return "pocket_skip:" + pocket_skipped
    return decision.reason


async def record_query_cache_hit(
    db: AsyncSession,
    *,
    bound,
    compiled_rls: CompiledPredicate | None = None,
    cached: "ExecuteResponse",
    user_identity: str,
    tenant_id: str,
    persona=None,
    client_kind: Optional[str] = None,
    origin_evidence: Optional[dict[str, Any]] = None,
    named_query_id: _owner_uuid.UUID | None = None,
    named_query_fallback_reason: str | None = None,
) -> str | None:
    """Persist observability for a result-cache HIT (F-030-03).

    Before this, ``_handle_execute`` returned the cached ``ExecuteResponse``
    BEFORE the logging/metrics/audit block, so a query repeated within the
    cache TTL produced no QueryLog row, no Prometheus increment, no
    ``query.execute`` audit record, and no per-user audit evidence no matter
    how many distinct users hit it. Usage analytics undercounted volume and
    top-users, and "who saw this data" was unanswerable from QueryLog for the
    hottest (cacheable, non-persona) queries.

    A cache hit is recorded so it counts toward volume / top-users analytics,
    with ``execution_ms=0`` as the served-from-cache signal (no source/
    aggregate/pocket execution happened). No miss row is written: the underlying
    route already ran (and was logged, including any miss) when the result was
    first cached — a cache hit is a HIT, never a miss, regardless of the route
    the cached value originally took.

    The original route is preserved by reconstructing the ``RouteDecision``
    from the cached response so the row keeps ``route_type="aggregate"`` (etc.)
    for volume analytics.

    Bug-6426: the row is stamped ``cache_status="cache_hit"`` so downstream
    ACCELERATION and COST-SAVINGS rollups can EXCLUDE it. A cache re-serve is
    NOT a new acceleration event — counting it as one inflates the acceleration
    rate shown to a customer/CFO, and averaging its zero ``execution_ms``/
    ``bytes_processed`` into the savings understates real per-hit cost. The
    ``route_type`` is retained for volume/top-user analytics, but the rollup
    reads ``cache_status`` to keep cache-serve and real acceleration distinct.
    """
    if origin_evidence is None:
        origin_evidence = cached_result_origin._cache_origin_evidence(cached)
    if origin_evidence is None:
        raise RuntimeError(
            "cached analytical answers require the source that served them"
        )
    decision = _owner_ir_logical_query.RouteDecision(
        route_type=cached.route_type,
        rewritten_query=cached.routed_sql or "",
        reason=cached.reason,
        aggregate_id=cached.aggregate_id,
        pocket_id=cached.pocket_id,
        security_compiled=compiled_rls,
        security_rules_applied=list(compiled_rls.applied_rules) if compiled_rls is not None else [],
    )
    # bytes_processed is reset to 0: no source bytes were scanned on a cache
    # hit. rows_returned is the served page size. execution_ms=0 distinguishes
    # the served-from-cache row from a real execution in the same route_type.
    await record_query_success(
        db,
        bound=bound,
        decision=decision,
        elapsed_ms=0,
        rows_returned=cached.rows_returned,
        bytes_processed=0,
        columns=list(cached.columns),
        user_identity=user_identity,
        tenant_id=tenant_id,
        persona=persona,
        client_kind=client_kind,
        log_miss=False,
        cache_status=CACHE_HIT_STATUS,
        origin_receipt_id=cached.receipt_id,
        origin_evidence=(
            origin_evidence
            if origin_evidence is not None
            else cached_result_origin._cache_origin_evidence(cached)
        ),
        named_query_id=named_query_id,
        named_query_fallback_reason=named_query_fallback_reason,
    )
    return str(decision.receipt_id) if decision.receipt_id else None


async def _record_composite_operand_telemetry(
    db: AsyncSession,
    child: DeferredExecutionEvidence,
    *,
    receipt: Any,
    user_identity: str,
    tenant_id: str,
    client_kind: str | None,
    composite_log_id: _owner_uuid.UUID,
) -> None:
    """Log one operand line of a composite answer under the composite's line.

    An operand served from a warm working table ran no route: it is logged as
    a re-serve (``cache_hit``) and records no optimizer miss.
    """
    reused = child.reused_generation is not None
    await _record_success_telemetry(
        db, receipt=receipt, step_id=str(child.decision.step_id),
        bound=child.bound, decision=child.decision,
        elapsed_ms=child.elapsed_ms, rows_returned=len(child.rows),
        bytes_processed=child.bytes_processed, user_identity=user_identity,
        tenant_id=tenant_id, persona=child.persona, client_kind=client_kind,
        log_miss=not reused,
        cache_status="cache_hit" if reused else None,
        parent_log_id=composite_log_id,
    )
