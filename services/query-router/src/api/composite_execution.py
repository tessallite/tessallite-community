"""Execution of a selected composite semantic program: governed operands, staging and the combined answer (Bug-10470: split out of ``routes``)."""
from __future__ import annotations

import dataclasses
import time
import uuid
from collections.abc import Mapping
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException
from fastapi import status
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db.runtime import RuntimeDatabaseUnavailable
from shared.db.runtime import RuntimeReceiptCommitUnknown
from shared.db.runtime import receipt_content_hash
from shared.db.runtime_workarea import WorkareaBusy, WorkareaCapacityExceeded, wait_for_workarea
from shared.db.runtime_workarea import WorkareaCleanupError
from shared.db.runtime_workarea import WorkareaStateError
from shared.error_sanitizer import client_status_code
from src.api._sql_disclosure import source_error_detail
from src.api.query_contracts import ComposedResultDimension
from src.api.query_contracts import DeferredExecutionEvidence
from src.api.query_contracts import ExecuteResponse
from src.api.query_contracts import ResultFreshness
from src.execution.dispatcher import model_result_max_rows, source_byte_limit
from src.ir.logical_query import LogicalQuery
from src.ir.logical_query import ResultTooLargeError
from src.ir.logical_query import RouteDecision
from src.ir.logical_query import UnsupportedComposedQueryError

if TYPE_CHECKING:
    from src.composition.semantic_program import PreparedSemanticAlignment
    from src.composition.semantic_program import PreparedSemanticProgram


def _best_effort_operand_receipt_draft(**fields: Any) -> Any:
    """The receipt draft of one part of a combined answer, or None.

    The same rule as the parent's receipt (Bug-11321): an internal log that
    cannot be built is logged and the answer goes on without it.
    """
    try:
        return _owner_src_receipts.build_execution_receipt_draft(**fields)
    except Exception:  # noqa: BLE001 - an internal log never fails the answer
        _owner_api_query_failure_log.logger.warning(
            "Receipt of a part of a combined answer could not be built; the answer goes on without it",
            exc_info=True,
        )
        return None


def _best_effort_parent_receipt_draft(**fields: Any) -> Any:
    """Build the receipt of a combined answer, or None when it cannot be built.

    RULE (owner decision, Bug-11321): the execution receipt is an INTERNAL
    LOG. A combined answer needs its working tables; it does not need its
    receipt. A receipt that cannot be built or written is logged and the
    answer is returned. Never make an answer wait on, or fail for, a receipt.
    """
    try:
        return _owner_composition_composite_receipt.build_parent_composite_receipt_draft(**fields)
    except Exception:  # noqa: BLE001 - an internal log never fails the answer
        _owner_api_query_failure_log.logger.warning(
            "Combined answer receipt could not be built; the answer is returned without it",
            exc_info=True,
        )
        return None


def _map_composite_execution_error(exc: Exception) -> HTTPException:
    """Map composition/runtime failures to the existing execute contracts."""
    if isinstance(exc, HTTPException):
        return exc
    if isinstance(exc, ResultTooLargeError):
        return HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=_owner_api_query_contracts._result_too_large_detail(exc),
        )
    if isinstance(
        exc,
        (
            RuntimeDatabaseUnavailable,
            RuntimeReceiptCommitUnknown,
            WorkareaCapacityExceeded,
            WorkareaCleanupError,
            WorkareaStateError,
        ),
    ):
        _owner_api_query_failure_log.logger.error("Selected composite composition runtime failed: %s", exc, exc_info=True)
        error_type = (
            "runtime_workarea_capacity"
            if isinstance(exc, WorkareaCapacityExceeded)
            else "runtime_database_unavailable"
            if isinstance(exc, (RuntimeDatabaseUnavailable, RuntimeReceiptCommitUnknown))
            else "runtime_workarea_cleanup"
            if isinstance(exc, WorkareaCleanupError)
            else "runtime_workarea_state"
        )
        return HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "message": (
                    "Many combined reports are running right now. Try again in a moment."
                    if isinstance(exc, WorkareaBusy)
                    else "The selected composite answer could not be durably completed."
                ),
                "error_type": error_type,
            },
        )
    if isinstance(exc, (TypeError, ValueError, UnsupportedComposedQueryError)):
        return HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=_owner_api_query_contracts._composed_query_unsupported_detail(exc),
        )
    _owner_api_query_failure_log.logger.error("Selected composite composition failed: %s", exc, exc_info=True)
    # Bug-11217: composition failures are internal-runtime errors, not a
    # source's own text; model_id=None keeps them closed whenever several
    # models were prepared in this request.
    return HTTPException(
        status_code=client_status_code(exc),
        detail=source_error_detail(exc, model_id=None),
    )







async def _retire_composite_reservations(reservations: Any) -> None:
    """Retire all BUILDING generations created before parent finalization."""
    cleanup_error: BaseException | None = None
    for reservation in reversed(tuple(reservations or ())):
        if getattr(reservation, "reused", False):
            # A shared published working table: another request's answer, not ours
            # to drop (the runtime's own cleanup skips it the same way).
            continue
        try:
            await _owner_db_runtime_workarea.retire_workarea_generation(
                reservation.generation_id,
                drop_relation=True,
            )
        except BaseException as exc:  # pragma: no cover - failure injection guard
            cleanup_error = cleanup_error or exc
    if cleanup_error is not None:
        raise WorkareaCleanupError(
            "selected composite composition failed and reservation cleanup failed"
        ) from cleanup_error


async def _finalize_composite_workarea(runtime_result: Any, receipt_draft: Any) -> Any:
    generations, receipt = await _owner_db_runtime_workarea.finalize_workarea_generations(
        runtime_result.usages, receipt_draft,
    )
    disposable = {
        generation.generation_id for generation in generations
        if generation.semantic_fingerprint is None
    }
    for reservation in runtime_result.reservations:
        if not reservation.reused and reservation.generation_id in disposable:
            try:
                await _owner_db_runtime_workarea.retire_workarea_generation(reservation.generation_id)
            except Exception:
                _owner_api_query_failure_log.logger.warning(
                    "Could not retire a disposable working table; runtime cleanup will retry",
                    exc_info=True,
                )
    return receipt


def _selected_server_row_cap(
    logical_query: LogicalQuery,
    row_limit: int | None,
) -> int | None:
    """Return the caller cap when it can bind after the SQL row window."""
    if row_limit is None:
        return None
    query_limit = getattr(logical_query, "limit", None)
    if query_limit is None or row_limit < query_limit:
        return row_limit
    return None


def _apply_selected_row_window(
    rows: Sequence[Mapping[str, Any]],
    *,
    logical_query: LogicalQuery,
    server_row_cap: int | None,
) -> tuple[tuple[dict[str, Any], ...], bool]:
    """Apply parent SQL controls, then the response cap to composed rows."""
    offset = getattr(logical_query, "offset", None) or 0
    limit = getattr(logical_query, "limit", None)
    windowed = list(rows[offset:] if offset else rows)
    if limit is not None:
        windowed = windowed[:limit]
    truncated = server_row_cap is not None and len(windowed) > server_row_cap
    if truncated:
        windowed = windowed[:server_row_cap]
    return tuple(dict(row) for row in windowed), truncated


def _composite_parent_bound(prepared_program: Any, logical_query: LogicalQuery, root_operand: Any | None):
    """Attribute the parent observation to its home model without a home child."""
    selected = prepared_program.selected
    home_composites = selected.declaration.get("composite_measures") or []
    if not home_composites:
        if root_operand is None:
            raise UnsupportedComposedQueryError("selected program has no root operand")
        return dataclasses.replace(root_operand.bound, logical_query=logical_query)
    by_id = {str(getattr(m, "id", "")): m for m in selected.shape.measures}
    home_measures = [by_id.get(str(home["id"])) for home in home_composites]
    if any(measure is None for measure in home_measures):
        raise UnsupportedComposedQueryError("composite home measure is unavailable")
    return dataclasses.replace(
        (root_operand or prepared_program.operands[0]).bound,
        logical_query=logical_query,
        model=selected.model,
        resolved_measures=home_measures,
        resolved_dimensions=[],
    )


def _composite_output_measures(prepared_program, parent_bound, columns, projections):
    """Read declared output identities from the prepared home and operand binds."""
    from src.composition.semantic_program import apply_parent_projections
    from src.semantic.output_measures import measure_metadata

    selected = prepared_program.selected
    if not selected.declaration.get("ordinary_derived"):
        return None
    home_ids = {str(home["id"]) for home in selected.declaration.get("composite_measures") or []}
    resolved_homes = {
        m.name.casefold(): m for m in parent_bound.resolved_measures
        if str(getattr(m, "id", None)) in home_ids
    }
    operands = {
        (operand_id, operand.measure_id): measure_metadata(measure, aggregation=operand.aggregation)
        for operand in prepared_program.operands
        for operand_id in operand.operand_ids
        for measure in operand.bound.resolved_measures
        if str(getattr(measure, "id", None)) == operand.measure_id
    }
    declared = {}
    for output in selected.semantic_program["output"]["columns"]:
        name = output["name"]
        source = output.get("source")
        if source:
            declared[name.casefold()] = operands.get((source["operand_id"], source["measure_id"]))
        elif name.casefold() in resolved_homes:
            declared[name.casefold()] = measure_metadata(resolved_homes[name.casefold()])
    canonical = [projection.canonical for projection in projections] if projections else columns
    _, [projected] = apply_parent_projections(
        columns=canonical, rows=[{column: declared.get(column.casefold()) for column in canonical}],
        projections=projections,
    )
    return {column: measure for column, measure in projected.items() if measure is not None}


def _comparison_unavailable(
    evidence: Sequence[DeferredExecutionEvidence | ExecuteResponse | None],
) -> bool:
    """Whether a child answer has time-comparison cells left empty (typed flag)."""
    return any(
        child is not None and bool(
            child.comparison_unavailable if isinstance(child, ExecuteResponse)
            else getattr(child.decision, "comparison_unavailable", False)
        ) for child in evidence
    )


def _composite_reason(
    evidence: Sequence[DeferredExecutionEvidence | ExecuteResponse | None],
    *, reason: str = "local composite semantic-program composition",
) -> str:
    """Carry only the period owner's public note, never child diagnostics."""
    from src.rewrite.period_operations import UNPROVEN_COUNTERPART_NOTE

    if _comparison_unavailable(evidence):
        reason += f". {UNPROVEN_COUNTERPART_NOTE}"
    return reason


def _composite_result_security_scope(
    program: PreparedSemanticProgram,
    root_persona: Any,
    evidence: Sequence[DeferredExecutionEvidence | None],
) -> str | None:
    root = _owner_composition_composite_receipt.composite_retained_result_scope_fingerprint(
        program, root_persona,
    )
    if root is None:
        return None
    operands = []
    for child in evidence:
        if child is None:
            continue
        scope = _owner_api_query_contracts._result_security_scope(
            model=child.bound.model, persona=child.persona,
            compiled=child.decision.security_compiled,
            fact_group_id=child.bound.logical_query.composed_fact_group_id,
        )
        if scope is None:
            return None
        operands.append(scope)
    return receipt_content_hash({"root": root, "operands": operands})



async def _execute_selected_composite_operands(
    prepared_program: Any,
    *,
    selected_model: Any,
    db: AsyncSession,
    user_identity: str,
    tenant_id: str,
    client_kind: str | None,
    force_route: str | None,
    requested_freshness: Any,
) -> list[DeferredExecutionEvidence | None]:
    """Admit governed children once: all warm, or all re-executed (Bug-11082)."""
    # Preparation has already run the ordinary bind/persona/RLS/CLS/router
    # path for every child.  Only the row runtime's explicit marker suppresses
    # physical execution for a non-conformed operand; its governed preparation
    # remains part of the selected-program proof.
    #
    # Bug-10041 / EXT-R1 F03: plan PUBLISHED reuse *before* source execute so a
    # warm hit does not pay for deferred observation that staging would discard.
    import src.api.query_observation as query_observation
    import src.api.query_result_freshness as query_result_freshness

    from src.composition.row_aligned_contract import (
        child_expected_columns,
        validate_program as _validate_row_program,
    )
    from src.composition.row_aligned_runtime import (
        capture_operand_source_bindings,
        published_reuse_enabled,
        try_lookup_published_row_aligned_operand,
    )

    validated_shape = _validate_row_program(prepared_program)
    key_columns = validated_shape.output_key_columns
    project_id = getattr(selected_model, "project_id", None)

    evidence: list[DeferredExecutionEvidence | None] = []
    try:
        # Lane 6 (owner, option C): all operands warm, or all re-run. A warm table
        # (up to the TTL old) combined with a freshly run operand would answer from
        # two points in time, so one cold operand discards every warm hit.
        warm: dict[int, Any] = {}
        route_freshness: dict[int, ResultFreshness] = {}
        if published_reuse_enabled():
            await capture_operand_source_bindings(db, prepared_program.operands)
            for index, operand in enumerate(prepared_program.operands):
                if bool(getattr(operand, "non_conformed", False)):
                    continue
                freshness = await query_result_freshness._result_freshness(
                    operand.decision, db, model_id=operand.model_id,
                )
                if freshness is not None:
                    route_freshness[index] = freshness
            for index, operand in enumerate(prepared_program.operands):
                if bool(getattr(operand, "non_conformed", False)):
                    continue
                freshness = route_freshness.get(index)
                if freshness is None:
                    warm = {}
                    break
                published = await try_lookup_published_row_aligned_operand(
                    prepared=operand,
                    key_columns=key_columns,
                    tenant_id=tenant_id,
                    project_id=project_id,
                    force_route=force_route,
                    requested_freshness=requested_freshness,
                    artifact_refreshed_at=freshness.last_refreshed_at,
                )
                if published is None:
                    warm = {}
                    break
                warm[index] = published
        # Bug-10473: a full runtime workarea refuses before any cold operand
        # spends source work; staging would otherwise refuse only afterwards.
        conforming_count = sum(
            1 for operand in prepared_program.operands
            if not bool(getattr(operand, "non_conformed", False))
        )
        cold_read_limit = await wait_for_workarea(
            lambda: _owner_composition_row_aligned_runtime.assert_workarea_admits_cold_operands(
                conforming_count - len(warm), conforming_count
            )
        )
        for index, operand in enumerate(prepared_program.operands):
            if bool(getattr(operand, "non_conformed", False)):
                evidence.append(None)
                continue
            published = warm.get(index)
            if published is not None:
                freshness = route_freshness[index]
                if getattr(published, "comparison_unavailable", False):
                    from src.rewrite.period_operations import UNPROVEN_COUNTERPART_NOTE

                    operand.decision.comparison_unavailable = True
                    operand.decision.reason = (
                        f"{operand.decision.reason}. {UNPROVEN_COUNTERPART_NOTE}"
                        if operand.decision.reason else UNPROVEN_COUNTERPART_NOTE
                    )
                step_id = str(uuid.uuid4())
                operand.decision.step_id = step_id
                expected_cols = child_expected_columns(operand, len(key_columns))
                receipt_draft = _best_effort_operand_receipt_draft(
                    bound=operand.bound,
                    decision=operand.decision,
                    tenant_id=tenant_id,
                    user_identity=user_identity,
                    elapsed_ms=0,
                    rows_returned=int(published.row_count or 0),
                    bytes_processed=int(published.byte_count or 0),
                    columns=list(expected_cols),
                    chosen_source=None,
                    persona=operand.persona,
                    client_kind=client_kind,
                    step_id=step_id,
                    origin_receipt_id=getattr(published, "receipt_id", None),
                )
                evidence.append(
                    DeferredExecutionEvidence(
                        bound=operand.bound,
                        decision=operand.decision,
                        rows=(),
                        columns=expected_cols,
                        chosen_source=None,
                        bytes_processed=int(published.byte_count or 0),
                        elapsed_ms=0,
                        persona=operand.persona,
                        receipt_draft=receipt_draft,
                        reused_generation=published,
                        tenant_id=tenant_id,
                        freshness=freshness.model_copy(
                            update={
                                "is_live": False,
                                "oldest_working_table_published_at": published.finalized_at,
                            },
                        ),
                        reuse_artifact_refreshed_at=freshness.last_refreshed_at,
                    )
                )
                continue
            # Bug-10603: the cold read stops at what staging could admit.
            with source_byte_limit(cold_read_limit):
                child = await query_observation.execute_deferred_observation(
                    bound=operand.bound,
                    decision=operand.decision,
                    db=db,
                    user_identity=user_identity,
                    tenant_id=tenant_id,
                    persona=operand.persona,
                    client_kind=client_kind,
                )
            before = route_freshness.get(index)
            if (
                before is not None
                and child.decision is operand.decision
                and child.decision.route_type in {"aggregate", "pocket"}
                and child.freshness is not None
                and before.last_refreshed_at == child.freshness.last_refreshed_at
            ):
                # A warm match must prove the same artifact refresh as the
                # rows we staged, even if its latest attempt later fails.
                child = dataclasses.replace(
                    child, reuse_artifact_refreshed_at=before.last_refreshed_at,
                )
            evidence.append(child)
    except HTTPException as exc:
        # The deferred observation path already emitted failure evidence; do
        # not let the outer /execute wrapper write a second pre-execution row.
        exc._tessallite_failure_logged = True  # type: ignore[attr-defined]
        raise
    except BaseException as exc:
        if isinstance(exc, Exception):
            raise _map_composite_execution_error(exc) from exc
        raise

    return evidence


async def _execute_selected_scalar_program(
    prepared_program: Any,
    *,
    logical_query: LogicalQuery,
    db: AsyncSession,
    user_identity: str,
    tenant_id: str,
    client_kind: str | None,
    request_started: float,
    semantic_program_id: Any,
    row_limit: int | None,
    force_route: str | None = None,
    requested_freshness: Any = None,
    home_persona: Any | None = None,
) -> ExecuteResponse:
    """Execute one prepared composite program and acknowledge it atomically."""
    import src.api.query_success_log as query_success_log

    from src.composition.semantic_program import PreparedSemanticProgram

    if not isinstance(prepared_program, PreparedSemanticProgram):
        raise _map_composite_execution_error(
            TypeError("selected composite preparation returned an invalid program")
        )
    selected_model = getattr(getattr(prepared_program, "selected", None), "model", None)
    selected_model_id = getattr(selected_model, "id", None)
    root_operands = [
        operand
        for operand in prepared_program.operands
        if str(getattr(operand, "model_id", "")) == str(selected_model_id)
    ]
    home_composite = isinstance(
        getattr(prepared_program.selected, "declaration", None), dict
    ) and bool(prepared_program.selected.declaration.get("composite_measures"))
    if not root_operands and not home_composite:
        raise _map_composite_execution_error(
            UnsupportedComposedQueryError(
                "The selected composite program has no prepared operand for its root model"
            )
        )
    root_operand = root_operands[0] if root_operands else None
    root_persona = home_persona if home_composite else root_operand.persona
    request_id = uuid.uuid4()
    parent_step_id = uuid.uuid4()
    parent_receipt_id = uuid.uuid4()

    evidence = await _execute_selected_composite_operands(
        prepared_program,
        selected_model=selected_model,
        db=db,
        user_identity=user_identity,
        tenant_id=tenant_id,
        client_kind=client_kind,
        force_route=force_route,
        requested_freshness=requested_freshness,
    )

    runtime_result = None
    try:
        runtime_result = await _owner_composition_scalar_operand_runtime.stage_and_combine_scalar_operands(
            prepared_program,
            tuple(evidence),
            request_id,
            tenant_id,
            getattr(selected_model, "project_id", None),
        )
    except HTTPException:
        raise
    except BaseException as exc:
        if isinstance(exc, Exception):
            raise _map_composite_execution_error(exc) from exc
        raise

    try:
        total_elapsed_ms = max(
            0,
            int((time.monotonic() - request_started) * 1000),
        )
        output_column = runtime_result.output_column.name
        raw_rows = ({output_column: runtime_result.output_value},)
        server_row_cap = _selected_server_row_cap(logical_query, row_limit)
        rows, truncated = _apply_selected_row_window(
            raw_rows,
            logical_query=logical_query,
            server_row_cap=server_row_cap,
        )
        parent_draft = _best_effort_parent_receipt_draft(
            program=prepared_program,
            runtime=runtime_result,
            parent_logical_query=logical_query,
            tenant_id=tenant_id,
            user_identity=user_identity,
            client_kind=client_kind,
            root_persona=root_persona,
            total_elapsed_ms=total_elapsed_ms,
            request_id=request_id,
            semantic_program_id=semantic_program_id,
            parent_step_id=parent_step_id,
            receipt_id=parent_receipt_id,
            result_rows_returned=len(rows),
        )
    except BaseException as exc:
        try:
            await _retire_composite_reservations(
                tuple(getattr(runtime_result, "reservations", ()))
            )
        except BaseException as cleanup_exc:
            if isinstance(cleanup_exc, Exception):
                raise _map_composite_execution_error(cleanup_exc) from cleanup_exc
            raise
        if isinstance(exc, Exception):
            raise _map_composite_execution_error(exc) from exc
        raise

    try:
        receipt = await _finalize_composite_workarea(
            runtime_result,
            parent_draft,
        )
    except HTTPException:
        raise
    except BaseException as exc:
        # The finalizer owns BUILDING-generation cleanup, including uncertain
        # commit resolution.  Never retire again after this call.
        if isinstance(exc, Exception):
            raise _map_composite_execution_error(exc) from exc
        raise

    child_rule_ids = sorted(
        {
            str(rule.get("rule_id"))
            for child in evidence
            for rule in (getattr(child.decision, "security_rules_applied", None) or [])
            if isinstance(rule, dict) and rule.get("rule_id")
        }
    )
    parent_decision = RouteDecision(
        route_type="composite",
        rewritten_query="",
        reason=_composite_reason(evidence),
        security_rules_applied=[{"rule_id": rule_id} for rule_id in child_rule_ids],
        comparison_unavailable=_comparison_unavailable(evidence),
    )
    parent_decision.receipt_id = str(receipt.receipt_id) if receipt is not None else None
    parent_decision.step_id = str(parent_step_id)
    parent_bound = _composite_parent_bound(prepared_program, logical_query, root_operand)

    # Child aggregate hits are pending until the one parent receipt is known to
    # have committed.  Each distinct prepared operand contributes at most one.
    for child in evidence:
        pending_credit = getattr(child.decision, "pending_hit_credit", None)
        if pending_credit is not None:
            await _owner_routing_aggregate_matcher.record_aggregate_hit(pending_credit, db)

    composite_log_id = uuid.uuid4()
    for child in evidence:
        await query_success_log._record_composite_operand_telemetry(
            db, child, receipt=receipt, user_identity=user_identity,
            tenant_id=tenant_id, client_kind=client_kind,
            composite_log_id=composite_log_id,
        )

    await query_success_log._record_success_telemetry(
        db,
        receipt=receipt,
        step_id=str(parent_step_id),
        bound=parent_bound,
        decision=parent_decision,
        elapsed_ms=total_elapsed_ms,
        rows_returned=len(rows),
        bytes_processed=sum(int(child.bytes_processed) for child in evidence),
        user_identity=user_identity,
        tenant_id=tenant_id,
        persona=root_persona,
        client_kind=client_kind,
        log_miss=False,
        account_source_bytes=False,
        log_id=composite_log_id,
    )
    from src.composition.semantic_program import apply_parent_projections

    projections = tuple(getattr(prepared_program, "parent_projections", ()) or ())
    response_columns, response_rows = apply_parent_projections(
        columns=[output_column],
        rows=list(rows),
        projections=projections,
    )
    answer = ExecuteResponse(
        rows=response_rows,
        columns=response_columns,
        output_measures=_composite_output_measures(prepared_program, parent_bound, [output_column], projections),
        column_roles=dict.fromkeys(response_columns, "measure"),
        persona_defaults_applied=_defaults_applied(prepared_program),
        column_types=dict.fromkeys(response_columns, runtime_result.output_column.sql_type.lower()),
        acceleration=_composite_acceleration(evidence),
        freshness=_owner_api_query_contracts.combine_result_freshness(
            [child.freshness for child in evidence if child is not None],
        ),
        route_type="composite",
        reason=parent_decision.reason,
        aggregate_id=None,
        pocket_id=None,
        execution_ms=total_elapsed_ms,
        bytes_processed=sum(int(child.bytes_processed) for child in evidence),
        rows_returned=len(rows),
        truncated=truncated,
        row_limit=server_row_cap,
        comparison_unavailable=parent_decision.comparison_unavailable,
        routed_sql=None,
        security_rules_applied=_owner_api_query_contracts._security_rule_ids(parent_decision),
        receipt_id=str(receipt.receipt_id) if receipt is not None else None,
        receipt_origin=None,
        **_owner_api_query_contracts._deployment_identity(prepared_program.selected.model),
    )
    if client_kind == "headless":
        answer._result_security_scope = _composite_result_security_scope(
            prepared_program, root_persona, evidence,
        )
    return answer



def _body_requested_freshness(body: Any) -> Any:
    """The request's freshness mode (``CURRENT`` when omitted); invalid input is 422."""
    from shared.saved_result_legality import parse_requested_freshness

    raw = getattr(body, "requested_freshness", None)
    try:
        return parse_requested_freshness(None if raw is None else raw.model_dump(mode="json"))
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc),
        ) from exc


async def _execute_selected_row_aligned_program(
    prepared_program: Any,
    *,
    logical_query: LogicalQuery,
    db: AsyncSession,
    user_identity: str,
    tenant_id: str,
    client_kind: str | None,
    request_started: float,
    semantic_program_id: Any,
    row_limit: int | None,
    force_route: str | None = None,
    requested_freshness: Any = None,
    home_persona: Any | None = None,
) -> ExecuteResponse:
    """Execute one exact-grain row program through the scalar parent seam."""
    import src.api.query_success_log as query_success_log

    from src.composition.semantic_program import PreparedSemanticProgram

    if not isinstance(prepared_program, PreparedSemanticProgram):
        raise _map_composite_execution_error(
            TypeError("selected row-aligned preparation returned an invalid program")
        )
    selected_model = getattr(getattr(prepared_program, "selected", None), "model", None)
    selected_model_id = getattr(selected_model, "id", None)
    root_operands = [
        operand
        for operand in prepared_program.operands
        if str(getattr(operand, "model_id", "")) == str(selected_model_id)
    ]
    home_composite = isinstance(
        getattr(prepared_program.selected, "declaration", None), dict
    ) and bool(prepared_program.selected.declaration.get("composite_measures"))
    if not root_operands and not home_composite:
        raise _map_composite_execution_error(
            UnsupportedComposedQueryError(
                "The selected row-aligned program has no prepared operand for its root model"
            )
        )
    root_operand = root_operands[0] if root_operands else None
    root_persona = home_persona if home_composite else root_operand.persona
    request_id = uuid.uuid4()
    parent_step_id = uuid.uuid4()
    parent_receipt_id = uuid.uuid4()

    evidence = await _execute_selected_composite_operands(
        prepared_program,
        selected_model=selected_model,
        db=db,
        user_identity=user_identity,
        tenant_id=tenant_id,
        client_kind=client_kind,
        force_route=force_route,
        requested_freshness=requested_freshness,
    )

    runtime_result = None
    try:
        offset = getattr(logical_query, "offset", None) or 0
        limit = getattr(logical_query, "limit", None)
        server_row_cap = _selected_server_row_cap(logical_query, row_limit)
        has_parent_window = bool(offset or limit is not None)
        stage_kwargs: dict[str, Any] = {}
        if row_limit is not None:
            stage_kwargs["row_limit"] = row_limit
        parent_order_by = tuple(
            getattr(prepared_program, "parent_order_by", ()) or ()
        )
        if parent_order_by:
            stage_kwargs["parent_order_by"] = parent_order_by
            stage_kwargs["parent_nulls_first"] = getattr(prepared_program, "parent_nulls_first", ())
            coalesce_order = getattr(prepared_program, "parent_order_coalesce", ())
            if any(value is not None for value in coalesce_order):
                stage_kwargs["parent_order_coalesce"] = coalesce_order
        if has_parent_window:
            stage_kwargs["parent_offset"] = offset
            stage_kwargs["parent_limit"] = limit
        runtime_result = await _owner_composition_row_aligned_runtime.stage_and_combine_row_aligned_operands(
            prepared_program,
            tuple(evidence),
            request_id,
            tenant_id,
            getattr(selected_model, "project_id", None),
            max_result_rows=await model_result_max_rows(db, selected_model.id),
            **stage_kwargs,
        )
    except HTTPException:
        raise
    except BaseException as exc:
        if isinstance(exc, Exception):
            raise _map_composite_execution_error(exc) from exc
        raise

    try:
        if getattr(runtime_result, "response_controls_applied", False):
            rows = tuple(dict(row) for row in runtime_result.rows)
            truncated = bool(getattr(runtime_result, "truncated", False))
        else:
            rows, truncated = _apply_selected_row_window(
                runtime_result.rows,
                logical_query=logical_query,
                server_row_cap=server_row_cap,
            )
        receipt_runtime = runtime_result
        if rows != tuple(runtime_result.rows):
            receipt_runtime = dataclasses.replace(runtime_result, rows=rows)
        total_elapsed_ms = max(
            0,
            int((time.monotonic() - request_started) * 1000),
        )
        parent_draft = _best_effort_parent_receipt_draft(
            program=prepared_program,
            runtime=receipt_runtime,
            parent_logical_query=logical_query,
            tenant_id=tenant_id,
            user_identity=user_identity,
            client_kind=client_kind,
            root_persona=root_persona,
            total_elapsed_ms=total_elapsed_ms,
            request_id=request_id,
            semantic_program_id=semantic_program_id,
            parent_step_id=parent_step_id,
            receipt_id=parent_receipt_id,
            result_rows_returned=len(rows),
        )
    except BaseException as exc:
        try:
            await _retire_composite_reservations(
                tuple(getattr(runtime_result, "reservations", ()))
            )
        except BaseException as cleanup_exc:
            if isinstance(cleanup_exc, Exception):
                raise _map_composite_execution_error(cleanup_exc) from cleanup_exc
            raise
        if isinstance(exc, Exception):
            raise _map_composite_execution_error(exc) from exc
        raise

    try:
        receipt = await _finalize_composite_workarea(
            runtime_result,
            parent_draft,
        )
    except HTTPException:
        raise
    except BaseException as exc:
        # Finalization owns cleanup for failed or uncertain transactions.  Do
        # not retire again after this call.
        if isinstance(exc, Exception):
            raise _map_composite_execution_error(exc) from exc
        raise

    child_rule_ids = sorted(
        {
            str(rule.get("rule_id"))
            for child in evidence
            if child is not None
            for rule in (getattr(child.decision, "security_rules_applied", None) or [])
            if isinstance(rule, dict) and rule.get("rule_id")
        }
    )
    parent_decision = RouteDecision(
        route_type="composite",
        rewritten_query="",
        reason=_composite_reason(evidence),
        security_rules_applied=[{"rule_id": rule_id} for rule_id in child_rule_ids],
        comparison_unavailable=_comparison_unavailable(evidence),
    )
    parent_decision.receipt_id = str(receipt.receipt_id) if receipt is not None else None
    parent_decision.step_id = str(parent_step_id)
    parent_bound = _composite_parent_bound(prepared_program, logical_query, root_operand)

    # Child aggregate evidence is consumed only once the parent receipt and
    # every staged generation have committed atomically.
    for child in evidence:
        if child is None:
            continue
        pending_credit = getattr(child.decision, "pending_hit_credit", None)
        if pending_credit is not None:
            await _owner_routing_aggregate_matcher.record_aggregate_hit(pending_credit, db)

    composite_log_id = uuid.uuid4()
    for child in evidence:
        if child is None:
            continue
        await query_success_log._record_composite_operand_telemetry(
            db, child, receipt=receipt, user_identity=user_identity,
            tenant_id=tenant_id, client_kind=client_kind,
            composite_log_id=composite_log_id,
        )

    bytes_processed = sum(
        int(child.bytes_processed) for child in evidence if child is not None
    )
    await query_success_log._record_success_telemetry(
        db,
        receipt=receipt,
        step_id=str(parent_step_id),
        bound=parent_bound,
        decision=parent_decision,
        elapsed_ms=total_elapsed_ms,
        rows_returned=len(rows),
        bytes_processed=bytes_processed,
        user_identity=user_identity,
        tenant_id=tenant_id,
        persona=root_persona,
        client_kind=client_kind,
        log_miss=False,
        account_source_bytes=False,
        log_id=composite_log_id,
    )
    from src.composition.semantic_program import apply_parent_projections

    runtime_columns = list(runtime_result.columns)
    response_columns = runtime_columns
    response_rows = list(rows)
    parent_projections = tuple(
        getattr(prepared_program, "parent_projections", ()) or ()
    )
    if parent_projections:
        response_columns, response_rows = apply_parent_projections(
            columns=response_columns,
            rows=response_rows,
            projections=parent_projections,
        )
    alignment_by_name = {key.semantic_key: key for key in prepared_program.output_alignment}
    canonical_names = {p.public_label: p.canonical for p in parent_projections}
    projected_alignment = {
        name: alignment_by_name[canonical_names.get(name, name)]
        for name in response_columns
        if canonical_names.get(name, name) in alignment_by_name
    }
    column_types = {name: key.key_data_type.lower() for name, key in projected_alignment.items()}
    if not prepared_program.output_alignment:
        total_types = {column["name"].casefold(): column["data_type"].lower()
                       for column in runtime_result.output_descriptors}
        column_types.update({
            name: total_types[canonical_names.get(name, name).casefold()]
            for name in response_columns
            if canonical_names.get(name, name).casefold() in total_types
        })
    answer = ExecuteResponse(
        rows=response_rows,
        columns=response_columns,
        output_measures=_composite_output_measures(
            prepared_program, parent_bound, runtime_columns, parent_projections,
        ),
        column_types=column_types,
        column_roles={
            name: "dimension" if name in projected_alignment else "measure"
            for name in response_columns
        },
        persona_defaults_applied=_defaults_applied(prepared_program),
        acceleration=_composite_acceleration(evidence),
        freshness=_owner_api_query_contracts.combine_result_freshness(
            [child.freshness for child in evidence if child is not None],
        ),
        route_type="composite",
        reason=parent_decision.reason,
        aggregate_id=None,
        pocket_id=None,
        execution_ms=total_elapsed_ms,
        bytes_processed=bytes_processed,
        rows_returned=len(response_rows),
        truncated=truncated,
        row_limit=server_row_cap,
        comparison_unavailable=parent_decision.comparison_unavailable,
        routed_sql=None,
        security_rules_applied=_owner_api_query_contracts._security_rule_ids(parent_decision),
        receipt_id=str(receipt.receipt_id) if receipt is not None else None,
        receipt_origin=None,
        **_owner_api_query_contracts._deployment_identity(prepared_program.selected.model),
    )
    # SQLAlchemy decodes JSONB when reading the runtime workarea. Its string
    # values are already JSON strings, even when they look like JSON literals.
    answer._jsonb_values_decoded = True
    if client_kind in {"headless", "plugin"}:
        answer._composed_dimensions = _structured_result_dimensions(prepared_program, projected_alignment)
    if client_kind == "headless":
        answer._result_security_scope = _composite_result_security_scope(
            prepared_program, root_persona, evidence,
        )
    return answer


def _structured_result_dimensions(
    program: PreparedSemanticProgram, projected_alignment: Mapping[str, PreparedSemanticAlignment],
) -> list[ComposedResultDimension]:
    """Describe the published keys that the composed query actually returned."""
    shape = program.selected.shape
    declarations = {str(d["id"]): d for d in shape.conformed_dimensions}
    result = []
    for name, key in projected_alignment.items():
        native = shape.dimensions_by_id.get(key.conformed_dimension_id)
        if native is not None:
            display_name = native.display_name
            is_time_dim = bool(native.is_time_dim)
        else:
            display_name = declarations.get(key.conformed_dimension_id, {}).get("display_name")
            bound_dimensions = [
                operand.bound.deployed_shape.dimensions_by_id.get(item.dimension_id)
                for operand in program.operands
                for item in operand.alignment
                if item.conformed_dimension_id == key.conformed_dimension_id
                and item.grain_rank == key.grain_rank and item.dimension_id is not None
                and operand.bound.deployed_shape is not None
            ]
            is_time_dim = bool(bound_dimensions) and all(
                getattr(dimension, "is_time_dim", False) for dimension in bound_dimensions
            )
        result.append(ComposedResultDimension(
            name=name,
            display_name=display_name,
            is_time_dim=is_time_dim,
            id=key.conformed_dimension_id,
            grain_rank=key.grain_rank,
        ))
    return result



def _defaults_applied(program) -> bool:
    return any(operand.persona_defaults_applied for operand in program.operands if not operand.non_conformed)


def _composite_acceleration(evidence) -> str | None:
    """Classify the execution evidence with the query-log presentation rule."""
    from shared.query_acceleration import composite_acceleration, line_acceleration

    return composite_acceleration([
        line_acceleration(
            getattr(child.decision, "route_type", None),
            "cache_hit" if child.reused_generation is not None else None,
        )
        for child in evidence if child is not None
    ])

import shared.db.runtime_workarea as _owner_db_runtime_workarea
import src.api.query_contracts as _owner_api_query_contracts
import src.api.query_failure_log as _owner_api_query_failure_log
import src.composition.composite_receipt as _owner_composition_composite_receipt
import src.composition.row_aligned_runtime as _owner_composition_row_aligned_runtime
import src.composition.scalar_operand_runtime as _owner_composition_scalar_operand_runtime
import src.receipts as _owner_src_receipts
import src.routing.aggregate_matcher as _owner_routing_aggregate_matcher
