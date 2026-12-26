"""Query failure logging, pre-execution failure records and the failure-spike alert (Bug-10470: split out of ``routes``)."""
from __future__ import annotations

import asyncio
import html
import logging
import time
import uuid
from collections import defaultdict
from collections import deque

from fastapi import HTTPException
from fastapi import status
from sqlalchemy.ext.asyncio import AsyncSession

from shared.config.bootstrap import system_snapshot_get
from shared.error_sanitizer import SourceFault, classify_source_error
from shared.metrics import MODEL_QUERY_ERRORS
from src.api.query_contracts import DEPLOYED_SNAPSHOT_INVALID


# F-030-14/B01: the failure-spike tracker is keyed by tenant, preserving the
# existing tenant-wide threshold/dedup behavior. Each in-window event also
# carries optional project context so project-scoped notification routes created
# by modelers are selected by the real producer dispatch.
#
# Still process-local: in multi-replica Cloud Run each replica tracks its own
# window. The replica-safe alternative, deriving the spike from QueryLog rows,
# remains the durable follow-up.
_failure_timestamps: dict[str, deque[tuple[float, uuid.UUID | str | None]]] = defaultdict(deque)
_failure_lock = asyncio.Lock()
_SPIKE_FAILURE_TYPES = frozenset({
    "query_planning_failed",
    "execution_error",
    "missing_source_table",
    "row_security_misconfigured",
    "routing_error",
    "snapshot_unavailable",
    "deployed_snapshot_unavailable",
    "timeout",
    SourceFault.POOL_EXHAUSTED.value,
    SourceFault.RESOURCE_LIMIT.value,
    SourceFault.UNREACHABLE.value,
})
_last_spike_alert: dict[str, float] = defaultdict(lambda: float("-inf"))


# Bug-7331: strong-reference set for background tasks spawned from the
# request path (same pattern as shared/webhooks/dispatcher.py). Without
# this the event loop may garbage-collect the Task mid-flight.
_background_tasks: set[asyncio.Task] = set()


def _spawn_background(coro) -> asyncio.Task:
    """Fire-and-forget with a strong reference so the GC can't reap it."""
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return task


async def _log_query_failure(
    db: AsyncSession,
    user_identity: str,
    tenant_id: str,
    bound,
    decision,
    start_ms: float,
    error_type: str,
    error_detail: str,
    persona_id: uuid.UUID | None = None,
    client_kind: str | None = None,
    named_query_id: uuid.UUID | None = None,
    named_query_fallback_reason: str | None = None,
) -> None:
    elapsed_ms = int((time.monotonic() - start_ms) * 1000)
    if bound and bound.model:
        _model = bound.model.display_name
        project = getattr(bound.model, "project", None)
        _project = getattr(project, "display_name", "") if project else ""
        _tenant = tenant_id
        MODEL_QUERY_ERRORS.labels(tenant=_tenant, project=_project, model_name=_model, error_type=error_type).inc()
        _owner_shared_metrics.MODEL_QUERY_DURATION.labels(tenant=_tenant, project=_project, model_name=_model).observe(elapsed_ms / 1000)
    _query_audit_logger.warning(
        "query_failed",
        extra={
            "user_email": user_identity,
            "tenant_id": tenant_id,
            "model_id": str(bound.model.id) if bound and bound.model else "",
            "model_name": getattr(bound.model, "display_name", "") if bound and bound.model else "",
            "route_type": decision.route_type if decision else "",
            "duration_ms": elapsed_ms,
            "row_count": 0,
            "error_type": error_type,
            "error_detail": error_detail[:500],
            "query_fingerprint": getattr(bound.logical_query, "query_fingerprint", "")[:16] if bound else "",
            "protocol": getattr(bound.logical_query, "protocol", "") if bound else "",
        },
    )
    try:
        await _owner_logging_query_logger.log_query_failure(
            db=db,
            bound_query=bound,
            decision=decision,
            execution_ms=elapsed_ms,
            user_identity=user_identity,
            persona_id=persona_id,
            client_kind=client_kind,
            error_type=error_type,
            error_detail=error_detail,
            named_query_id=named_query_id,
            named_query_fallback_reason=named_query_fallback_reason,
        )
    except Exception:
        logger.warning("Failed to persist query failure log", exc_info=True)

    project_id = None
    if bound and bound.model:
        project_id = getattr(bound.model, "project_id", None)

    if error_type in _SPIKE_FAILURE_TYPES:
        await _check_failure_spike(tenant_id, project_id=project_id)


def _source_failure_type(exc: Exception) -> str:
    """Keep source statement refusals out of the operational alert counter."""
    fault = classify_source_error(exc)
    if fault in {
        SourceFault.INVALID_QUERY, SourceFault.UNAGGREGATED_COLUMN,
        SourceFault.QUANTILE_UNSUPPORTED, SourceFault.CANCELLED,
        SourceFault.POOL_EXHAUSTED, SourceFault.RESOURCE_LIMIT, SourceFault.UNREACHABLE,
        SourceFault.COST_LIMIT,
    }:
        return fault.value
    return "execution_error"


def _preexec_error_type(exc: HTTPException) -> str:
    """Classify a pre-execution HTTPException for the QueryLog error_type.

    Bug-7674: parse / bind / persona-gate / route-stage failures raise
    HTTPException before a BoundQuery exists, so ``_log_query_failure`` (which
    keys much of its metadata off ``bound``) was never called for them. This
    maps the raised status + typed detail to a stable ``error_type`` label so
    the log viewer's status=error filter, failure-spike alerting, and CSV
    exports see the same failure classes the execution boundary already
    records. The values mirror the Fable F-030-02 recommendation
    (parse_error / binding_error / not_deployed / persona_denied /
    routing_rejected). The snapshot error code distinguishes a deployment that
    needs repair from an undeployed model, which also returns HTTP 409.
    Otherwise a producer's typed ``error_type`` takes precedence over the
    status-code classification.
    """
    detail = exc.detail
    error_type = None
    if isinstance(detail, dict):
        if detail.get("error_code") == DEPLOYED_SNAPSHOT_INVALID:
            return "snapshot_unavailable"
        error_type = detail.get("error_type")
    if error_type:
        return str(error_type)[:64]
    code = exc.status_code
    if code == status.HTTP_400_BAD_REQUEST:
        return "parse_error"
    if code == status.HTTP_409_CONFLICT:
        return "not_deployed"
    if code == status.HTTP_503_SERVICE_UNAVAILABLE:
        return "snapshot_unavailable"
    if code == status.HTTP_403_FORBIDDEN:
        return "persona_denied"
    if code == status.HTTP_422_UNPROCESSABLE_CONTENT:
        return "binding_error"
    if code == status.HTTP_500_INTERNAL_SERVER_ERROR:
        return "routing_error"
    return "routing_rejected"


def _typed_refusal_log_fields(exc: HTTPException) -> tuple[str, str]:
    """``(error_type, error_detail)`` for a typed refusal raised while a routed
    query is executed, for example ``NO_SOURCE_RESOLVABLE`` or
    ``CROSS_SOURCE_UNSUPPORTED`` from ``_resolve_query_source``.

    Bug-8524: the producer's own ``error_type`` or ``error_code`` names the
    failure; only a refusal that carries neither falls back to the status-code
    classification of a pre-execution failure.
    """
    detail = exc.detail
    if isinstance(detail, dict):
        error_type = str(
            detail.get("error_type") or detail.get("error_code") or ""
        ).lower()[:64]
        message = detail.get("message") or detail.get("detail") or detail
    else:
        error_type, message = "", detail
    return error_type or _preexec_error_type(exc), str(message)


async def _log_preexec_failure(
    db: AsyncSession,
    user_identity: str,
    tenant_id: str,
    raw_query: str,
    protocol: str,
    exc: HTTPException,
    start_ms: float,
    persona_id: uuid.UUID | None = None,
    client_kind: str | None = None,
    named_query_id: uuid.UUID | None = None,
    named_query_fallback_reason: str | None = None,
) -> None:
    """Persist a QueryLog error row for a pre-execution failure (Bug-7674).

    Best-effort and never raises: a failure to record the observability row must
    not convert a clean 4xx into a 500. Writes with ``bound=None`` (no model
    resolved yet), the raw request query, and a classified ``error_type``. Uses
    ``log_query_failure`` directly (it already tolerates ``bound_query=None``,
    defaulting protocol/raw_query/route_type) so the miss-log is untouched — a
    pre-execution failure is not a route miss. Emits the same query-audit
    warning line and failure-spike check the execution boundary emits.
    """
    error_type = _preexec_error_type(exc)
    detail = exc.detail
    if isinstance(detail, dict):
        error_detail = str(detail.get("message") or detail)
    else:
        error_detail = str(detail)
    elapsed_ms = int((time.monotonic() - start_ms) * 1000)
    _query_audit_logger.warning(
        "query_failed",
        extra={
            "user_email": user_identity,
            "tenant_id": tenant_id,
            "model_id": "",
            "model_name": "",
            "route_type": "",
            "duration_ms": elapsed_ms,
            "row_count": 0,
            "error_type": error_type,
            "error_detail": error_detail[:500],
            "query_fingerprint": "",
            "protocol": protocol or "",
        },
    )
    try:
        await _owner_logging_query_logger.log_query_failure(
            db=db,
            bound_query=None,
            decision=None,
            execution_ms=elapsed_ms,
            user_identity=user_identity,
            persona_id=persona_id,
            client_kind=client_kind,
            error_type=error_type,
            error_detail=error_detail,
            raw_query_override=raw_query,
            protocol_override=protocol,
            named_query_id=named_query_id,
            named_query_fallback_reason=named_query_fallback_reason,
        )
    except Exception:
        logger.warning("Failed to persist pre-execution query failure log", exc_info=True)
    if error_type in _SPIKE_FAILURE_TYPES or exc.status_code >= status.HTTP_500_INTERNAL_SERVER_ERROR:
        try:
            await _check_failure_spike(tenant_id)
        except Exception:
            logger.warning("Pre-execution failure-spike check failed", exc_info=True)


async def _check_failure_spike(
    tenant_id: str,
    *,
    project_id: uuid.UUID | str | None = None,
) -> None:
    # F-18: Protect shared _failure_timestamps with asyncio.Lock
    # F-030-14/B01: threshold + dedup stay tenant-scoped, while the alert
    # dispatch below fans out to project-scoped routes represented in the
    # current tenant window.
    window_seconds = int(system_snapshot_get("query.failure_spike_window_seconds"))
    threshold = int(system_snapshot_get("query.failure_spike_threshold"))
    async with _failure_lock:
        now = time.monotonic()
        cutoff = now - window_seconds
        window = _failure_timestamps[tenant_id]
        window.append((now, project_id))
        while window and window[0][0] < cutoff:
            window.popleft()
        if len(window) < threshold:
            return
        if now - _last_spike_alert[tenant_id] < window_seconds:
            return
        _last_spike_alert[tenant_id] = now
        count = len(window)
        project_ids_by_key: dict[str, uuid.UUID | str] = {}
        project_counts_by_key: dict[str, int] = defaultdict(int)
        for _, event_project_id in window:
            if event_project_id is not None:
                project_key = str(event_project_id)
                project_ids_by_key.setdefault(project_key, event_project_id)
                project_counts_by_key[project_key] += 1
        project_scopes = [
            (project_id, project_counts_by_key[project_key])
            for project_key, project_id in project_ids_by_key.items()
        ]
    # Bug-7331: the dispatch fans out to N notification routes, each of which
    # may block for up to 30 s (SMTP). Running inline on the
    # query-failure response path held the BI client's error response hostage
    # for the entire fan-out duration. Move dispatch to a background task with
    # its own DB session so the error response returns immediately.
    _spawn_background(
        _dispatch_spike_alerts(tenant_id, count, project_scopes, window_seconds)
    )


async def _dispatch_spike_alerts(
    tenant_id: str,
    count: int,
    project_scopes: list[tuple],
    window_seconds: int,
) -> None:
    """Bug-7331: background dispatch of query-failure-spike alerts.

    Opens its own DB session so the request-scoped session is not held open
    for the duration of the fan-out. Failures are logged but never raised.
    """
    try:
        from shared.alerting.dispatcher import dispatch_alert
        if window_seconds % 60 == 0:
            window_label = f"{window_seconds // 60} min"
        else:
            window_label = f"{window_seconds} sec"
        async for db in _owner_db_session.get_tenant_db(tenant_id):
            # Bug-7337: name projects as users know them, not by id.
            project_ids = [project_id for project_id, _ in project_scopes]
            names = {}
            try:
                if project_ids:
                    names = {
                        str(row.id): row.display_name
                        for row in (await db.execute(
                            _owner_sqlalchemy.select(_owner_db_models.Project.id, _owner_db_models.Project.display_name)
                            .where(_owner_db_models.Project.id.in_(project_ids))
                        )).all()
                    }
                await db.commit()
            except Exception:
                await db.rollback()
                logger.warning("Project names unavailable for failure spike alert", exc_info=True)
            dispatch_scopes: list[tuple[uuid.UUID | str | None, str, str]] = [
                (
                    None,
                    (
                        f"<strong>{count}</strong> query failures detected in the last "
                        f"{window_label} for tenant "
                        f"<strong>{html.escape(str(tenant_id))}</strong>."
                    ),
                    f"{count} failures in {window_label} (tenant: {tenant_id})",
                )
            ]
            for scoped_project_id, project_count in project_scopes:
                project_name = names.get(str(scoped_project_id), str(scoped_project_id))
                dispatch_scopes.append((
                    scoped_project_id,
                    (
                        f"Tenant <strong>{html.escape(str(tenant_id))}</strong> had <strong>{count}</strong> "
                        f"query failures in the last {window_label}, "
                        f"including <strong>{project_count}</strong> for project "
                        f"<strong>{html.escape(project_name)}</strong>."
                    ),
                    (
                        f"{count} tenant failures in {window_label}; "
                        f"{project_count} for project: {project_name}"
                    ),
                ))
            for scoped_project_id, scope_html, scope_text in dispatch_scopes:
                await dispatch_alert(
                    db,
                    event_type="query_failure_spike",
                    project_id=scoped_project_id,
                    # F-022-03: each scope (tenant-wide vs per-project) is a
                    # distinct incident; the dedup window still limits repeats.
                    incident_key=f"query_failure_spike:{scoped_project_id}",
                    # The first scope gives the tenant-wide routes the total.
                    tenant_already_alerted=scoped_project_id is not None,
                    subject=f"Query failure spike: {count} failures in {window_label}",
                    body_html=(
                        f"<h2>Query Failure Spike</h2>"
                        f"<p>{scope_html}</p>"
                    ),
                    body_text=f"Query failure spike: {scope_text}",
                )
    except Exception:
        logger.warning("Failed to dispatch failure spike alert", exc_info=True)



_query_audit_logger = logging.getLogger("tessallite.query_audit")

logger = logging.getLogger("src.api.routes")

import shared.db.models as _owner_db_models
import shared.db.session as _owner_db_session
import shared.metrics as _owner_shared_metrics
import sqlalchemy as _owner_sqlalchemy
import src.logging.query_logger as _owner_logging_query_logger
