"""Execute an admitted route, observe the outcome and recover eligible source fallbacks."""
from __future__ import annotations

import time
import uuid as _owner_uuid
from typing import Any, Optional

import sqlalchemy as _owner_sqlalchemy
from fastapi import HTTPException, status
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

import shared.query_log_client_kinds as shared_query_log_client_kinds
import src.api.composite_execution as _owner_api_composite_execution
import src.api.governed_query as _owner_api_governed_query
import src.api.query_contracts as _owner_api_query_contracts
import src.api.query_failure_log as _owner_api_query_failure_log
import src.api.query_result_freshness as query_result_freshness
import src.api.query_success_log as query_success_log
import src.api.routed_execution as routed_execution
import src.api.source_error_classification as _owner_api_source_error_classification
import src.ir.logical_query as _owner_ir_logical_query
import src.rewrite.query_rewriter as rewrite_query_rewriter
import src.routing.aggregate_matcher as _owner_routing_aggregate_matcher
from shared.connection_scope import CrossProjectConnectionError
from shared.db.models import AggregateDefinition, DataSource, DataTarget
from shared.error_sanitizer import (
    CLIENT_MESSAGES,
    SourceFault,
    client_status_code,
    is_arithmetic_overflow_error,
)
from shared.source_executor import QueryTimeoutError
from shared.source_updates import read_source_invalidation
from src.api._sql_disclosure import (
    row_security_misconfigured_detail,
    row_security_scope_detail,
    source_error_detail,
)
from src.api.governed_query import _effective_security_column_owners
from src.api.query_contracts import DeferredExecutionEvidence
from src.api.source_error_classification import (
    _extract_missing_relation_name,
    _rls_column_disclosure_guard,
    _rls_scope_failure,
)
from src.ir.logical_query import (
    BoundQuery,
    MeasureUndefinedAtGrainError,
    ResultTooLargeError,
    RouteDecision,
    SemanticBindingError,
)
from src.routing.aggregate_generation_guard import AggregateBindingMismatchError
from src.routing.aggregate_matcher import AggregateSkipReason
from src.routing.artifact_generation_guard import (
    ArtifactGenerationChangedError,
    generation_conditions,
)
from src.rewrite.dialects import AGGREGATE_OVERFLOW_FALLS_BACK, dialect_capability
from src.routing.router import _inject_security_where


async def execute_with_observation(
    *,
    bound,
    decision: _owner_ir_logical_query.RouteDecision,
    db: AsyncSession,
    user_identity: str,
    tenant_id: str,
    persona=None,
    client_kind: Optional[str] = None,
    named_query_id: _owner_uuid.UUID | None = None,
    named_query_fallback_reason: str | None = None,
    deferred: bool = False,
) -> tuple[list[dict], int, list[str], DataSource | DataTarget, int, _owner_ir_logical_query.RouteDecision]:
    """Run a routed query through the full observed execution pipeline.

    Returns ``(rows, bytes_processed, columns, chosen_source,
    elapsed_ms, decision)`` — ``decision`` may differ from the input
    when the missing-relation fallback re-routed to source.

    Bug-9745: a missing-column source error is checked against the compiled
    row-security predicate carried on ``decision.security_compiled`` (Bug-7033)
    before its text is returned, so a security rule's internal column name is
    never disclosed. Reading it off the decision covers all three seams without
    each caller having to pass it.
    """
    persona_uuid = persona.id if persona is not None else None
    start_ms = time.monotonic()


    try:
        rows, bytes_processed, columns, chosen_source = await routed_execution.execute_routed_query(bound, decision, db)
    except MeasureUndefinedAtGrainError as e:
        # Bug-11016: detected from the answer itself (a row holds several
        # periods). The same typed 422 as when the rewrite raises it.
        raise _owner_api_governed_query._undefined_at_grain(e)
    except ResultTooLargeError as e:
        await _owner_api_query_failure_log._log_query_failure(
            db, user_identity, tenant_id, bound, decision, start_ms,
            "result_too_large", str(e), persona_id=persona_uuid,
            client_kind=client_kind, named_query_id=named_query_id,
            named_query_fallback_reason=named_query_fallback_reason,
        )
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=_owner_api_query_contracts._result_too_large_detail(e),
        )
    except QueryTimeoutError as e:
        await _owner_api_query_failure_log._log_query_failure(
            db, user_identity, tenant_id, bound, decision, start_ms,
            "timeout", str(e), persona_id=persona_uuid,
            client_kind=client_kind, named_query_id=named_query_id,
            named_query_fallback_reason=named_query_fallback_reason,
        )
        raise HTTPException(status_code=status.HTTP_408_REQUEST_TIMEOUT, detail=str(e))
    except CrossProjectConnectionError as e:
        # Bug-5325: the project of the model owning the query has no such
        # source/target connection (legacy/imported malformed row). The guard already fired BEFORE any SQL ran, so the query is
        # rejected fail-closed. Surface it as a clean 422 misconfiguration error
        # rather than letting it fall through to the generic 502 execution path.
        await _owner_api_query_failure_log._log_query_failure(
            db, user_identity, tenant_id, bound, decision, start_ms,
            "cross_project_connection", str(e),
            persona_id=persona_uuid, client_kind=client_kind,
            named_query_id=named_query_id,
            named_query_fallback_reason=named_query_fallback_reason,
        )
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(e),
        )
    except HTTPException as e:
        # Bug-8524: a typed refusal raised while choosing the connection (no
        # source configured, a query touching several sources) keeps its own
        # status and body. Every caller treats an exception from this pipeline
        # as already logged, so the failure row is written here.
        _error_type, _error_detail = _owner_api_query_failure_log._typed_refusal_log_fields(e)
        await _owner_api_query_failure_log._log_query_failure(
            db, user_identity, tenant_id, bound, decision, start_ms,
            _error_type, _error_detail, persona_id=persona_uuid,
            client_kind=client_kind, named_query_id=named_query_id,
            named_query_fallback_reason=named_query_fallback_reason,
        )
        e._tessallite_failure_logged = True
        raise
    except Exception as e:
        # Bug-8392 (pocket) / Bug-8457 (aggregate): a cache artifact whose
        # physical generation changed between admission and scan takes the SAME
        # recovery as a missing cache table — discard and re-route to source with
        # the compiled row-security predicate re-injected. It is NOT a missing
        # table, so the "flag it unservable" legs below are skipped for BOTH
        # artifact kinds: the artifact is healthy, it was simply refreshed
        # underneath us, and demoting it would force a needless rebuild.
        _generation_changed = isinstance(e, ArtifactGenerationChangedError)
        # A stored SUM can exceed the widened AVG operand's integral range
        # while the source AVG still fits. Recover through the existing governed
        # source path; this is not evidence that the aggregate table is missing.
        _aggregate_overflow = (
            decision.route_type == "aggregate"
            and dialect_capability(decision.target_dialect, AGGREGATE_OVERFLOW_FALLS_BACK)
            and is_arithmetic_overflow_error(e)
        )
        if _generation_changed:
            # The guard raises with the SPECIFIC cause (no longer servable,
            # location rebound, built for another deployed version, storage
            # re-pointed, no longer provably RLS-safe, not the admitted
            # generation, or the stamp moved across the scan). Log it: without
            # this an operator seeing repeated cache fallbacks cannot tell which
            # gate fired, and the recorded route reason below is necessarily
            # generic.
            _owner_api_query_failure_log.logger.warning(
                "Bug-8392/Bug-8457: %s route refused at execution time "
                "(model=%s): %s",
                decision.route_type, getattr(bound.model, "slug", None), e,
            )
        if decision.route_type in ("aggregate", "pocket") and (
            _owner_api_source_error_classification._is_missing_relation_error(e)
            or _generation_changed or _aggregate_overflow
        ):
            # Bug-5346: the routed aggregate's physical table is missing (it was
            # never materialised, or was dropped, while the definition stayed
            # `active`). Best-effort flag the (still-`active`) definition `pending`
            # so the aggregate matcher stops routing to a vanished table (ending
            # the repeated source-fallback) and the optimizer sweep rebuilds it.
            # Isolated in a SAVEPOINT and fully swallowed so it can NEVER affect
            # the already-correct source-fallback response below.
            _missing_agg_id = (
                decision.aggregate_id
                # Only a proved permanent binding mismatch is demoted; normal
                # generation movement and resolution uncertainty stay untouched.
                # Bug-8457: a generation change is NOT a missing table. Flagging
                # a healthy, freshly-rebuilt aggregate "pending" here would take
                # it out of the serving pool and queue a redundant rebuild on
                # every lost race — the same reason the pocket leg below already
                # excludes it.
                if decision.route_type == "aggregate" and not _aggregate_overflow and (
                    not _generation_changed or isinstance(e, AggregateBindingMismatchError)
                )
                else None
            )
            admitted = getattr(decision, "admitted_generation", None)
            # A proved permanent binding mismatch, unless the demotion below
            # finds a replacement already landed (then it is a lost race).
            _binding_mismatch = isinstance(e, AggregateBindingMismatchError)
            if _missing_agg_id and (admitted is not None or isinstance(e, AggregateBindingMismatchError)):
                try:
                    async with db.begin_nested():
                        demotion = update(AggregateDefinition).where(
                            AggregateDefinition.id == _missing_agg_id,
                            AggregateDefinition.status == "fresh",
                        )
                        if isinstance(e, AggregateBindingMismatchError):
                            # Bug-9138: stale evidence cannot demote a refresh,
                            # a binding repair or any other replacement row.
                            from sqlalchemy import JSON, or_

                            conditions = []
                            for key, value in e.observed_values.items():
                                column = getattr(AggregateDefinition, key)
                                if value is None and isinstance(column.type, JSON):
                                    # ORM JSON reads expose SQL NULL and JSON null
                                    # as None. Both represent the observed absence.
                                    conditions.append(or_(column.is_(None), column == JSON.NULL))
                                else:
                                    conditions.append(column.is_not_distinct_from(value))
                            demotion = demotion.where(*conditions)
                        else:
                            demotion = demotion.where(*generation_conditions(AggregateDefinition, admitted))
                        changed = await db.execute(demotion.values(status="pending"))
                        if changed.rowcount == 0:
                            _generation_changed = True
                            _binding_mismatch = False
                except Exception:
                    _owner_api_query_failure_log.logger.warning(
                        "Bug-5346: could not flag missing aggregate %s as pending",
                        _missing_agg_id, exc_info=True,
                    )
            # Bug-6986: mirror the aggregate leg for pockets. When a pocket
            # route fails because its physical table is missing, transition
            # the pocket out of "fresh" so the matcher stops re-selecting it.
            # Without this the pocket stays "fresh" and every subsequent
            # matching query pays a failed pocket execution + source fallback.
            _missing_pocket_id = (
                decision.pocket_id
                if decision.route_type == "pocket" and not _generation_changed
                else None
            )
            if _missing_pocket_id and admitted is not None:
                from shared.db.models import PocketDefinition
                try:
                    async with db.begin_nested():
                        changed = await db.execute(
                            update(PocketDefinition)
                            .where(
                                PocketDefinition.id == _missing_pocket_id,
                                PocketDefinition.status == "fresh",
                                *generation_conditions(PocketDefinition, admitted),
                            )
                            .values(
                                status="stale",
                                failure_reason=(
                                    "Physical pocket table missing at query time; "
                                    "fell back to source (Bug-6986)"
                                ),
                                population_eligibility="unknown",
                                population_eligibility_reason=None,
                                population_proof_fingerprint=None,
                                row_manifest=None,
                                active_refresh_run_id=None,
                                built_for_version_id=None,
                                built_for_epoch=None,
                            )
                        )
                        if changed.rowcount == 0:
                            _generation_changed = True
                except Exception:
                    _owner_api_query_failure_log.logger.warning(
                        "Bug-6986: could not flag missing pocket %s as stale",
                        _missing_pocket_id, exc_info=True,
                    )
            # F-006-01: re-rewrite for the SOURCE connection in the SOURCE
            # dialect. ``decision.target_dialect`` on an aggregate route is the
            # aggregate TARGET dialect (where the cache table lives); using it
            # would emit target-dialect SQL (e.g. PostgreSQL quoting) against a
            # cross-database source (BigQuery/Spark) and fail with a second,
            # more confusing error instead of recovering. ``source_dialect``
            # carries the source connection's dialect; fall back to
            # ``target_dialect`` for same-database routes where they coincide.
            _fallback_source_dialect = decision.source_dialect or decision.target_dialect
            # Bug-7808: wrap the fallback re-rewrite (rewrite_for_source +
            # _inject_security_where) in failure logging so a non-HTTPException
            # there produces a QueryLog row and a proper error, instead of
            # propagating as a bare 500 with no observability.
            try:
                # Recovery is a new live-source route. Apply the same legality
                # before rewriting, which may itself read period members.
                _owner_api_governed_query._refuse_unprovable_freshness(bound, _owner_ir_logical_query.RouteDecision(
                    route_type="source", rewritten_query="", reason="Cache artifact recovery",
                ))
                _sec_compiled = getattr(decision, "security_compiled", None)
                _fallback_sql = await rewrite_query_rewriter.rewrite_for_source(
                    bound, db, target_dialect=_fallback_source_dialect,
                    security_column_owners=_effective_security_column_owners(_sec_compiled, persona),
                )
                # Codex R1 fix: when the original aggregate route was chosen
                # under active RLS (Bug-7033), the compiled predicate must be
                # re-injected into the fallback source SQL. Without this, a
                # missing aggregate table causes the fallback to serve
                # unfiltered rows — a data-exposure regression.
                if _sec_compiled is not None:
                    _rendered_before_security = _fallback_sql
                    _fallback_sql = _inject_security_where(
                        _fallback_sql, _sec_compiled,
                        dialect=_fallback_source_dialect or "postgres",
                    )
                    # The fallback rewrite published its table identities and
                    # SQL together. Keep that same evidence on the statement
                    # returned by the injector, before the new source decision.
                    _fallback_evidence = getattr(bound, "source_evidence", None)
                    if (
                        _fallback_evidence is None
                        or _fallback_evidence.rendered_sql != _rendered_before_security
                        or _fallback_evidence.rendered_security_stage != "pre_injection"
                    ):
                        raise SemanticBindingError(
                            "The fallback SQL does not match its source-table render."
                        )
                    _fallback_evidence.rendered_sql = _fallback_sql
                    _fallback_evidence.rendered_security_stage = "post_injection"
            except HTTPException:
                raise
            except _owner_ir_logical_query.DeployedSnapshotUnavailableError as _snapshot_err:
                # Bug-8515: the fallback re-rewrite goes through the same
                # join-graph loader as the primary route, so it can fail closed
                # on an unusable deployed snapshot too. Bug-7808's generic
                # branch below mapped that to a 502 "could not be rewritten for
                # the source connection — check the model configuration", which
                # both mislabels the condition (the deployment needs repair,
                # nothing is misconfigured) and gives the wrong retry semantic.
                # Keep the Bug-7808 observability contract (a QueryLog row for
                # every fallback-rewrite failure) but with the typed status and
                # error_type. This catch MUST precede ``except Exception``.
                _owner_api_query_failure_log.logger.error(
                    "Bug-8515: fallback re-rewrite hit an unusable deployed "
                    "snapshot: %s (model=%s)",
                    _snapshot_err, bound.model.slug,
                )
                await _owner_api_query_failure_log._log_query_failure(
                    db, user_identity, tenant_id, bound, decision,
                    start_ms, "snapshot_unavailable", str(_snapshot_err),
                    persona_id=persona_uuid, client_kind=client_kind,
                    named_query_id=named_query_id,
                    named_query_fallback_reason=named_query_fallback_reason,
                )
                raise _owner_api_query_contracts.DeployedSnapshotConflict(str(_snapshot_err))
            except Exception as _rewrite_err:
                _owner_api_query_failure_log.logger.error(
                    "Bug-7808: fallback re-rewrite failed: %s (model=%s)",
                    _rewrite_err, bound.model.slug, exc_info=True,
                )
                await _owner_api_query_failure_log._log_query_failure(
                    db, user_identity, tenant_id, bound, decision,
                    start_ms, "routing_error", str(_rewrite_err),
                    persona_id=persona_uuid, client_kind=client_kind,
                    named_query_id=named_query_id,
                    named_query_fallback_reason=named_query_fallback_reason,
                )
                raise HTTPException(
                    status_code=status.HTTP_502_BAD_GATEWAY,
                    detail=(
                        "The query could not be rewritten for the source "
                        "connection after a cache-table fallback. "
                        "Check the model configuration."
                    ),
                )
            source_invalidation = None
            if _generation_changed:
                try:
                    async with db.begin_nested():
                        source_invalidation = await read_source_invalidation(
                            db, bound.model.id, decision.route_type, decision.aggregate_id or decision.pocket_id,
                        )
                except (_owner_sqlalchemy.exc.SQLAlchemyError, ValueError):
                    _owner_api_query_failure_log.logger.warning(
                        "Could not read source update freshness for model %s", bound.model.id, exc_info=True,
                    )
            # The declared code of this recovery. The counted miss, the route
            # log and the trace name the cause with it (constitution 4.19);
            # ``reason`` below stays the explanation for people.
            if _binding_mismatch:
                _recovery_code = AggregateSkipReason.STORAGE_BINDING_MISMATCH
            elif _generation_changed:
                _recovery_code = AggregateSkipReason.ARTIFACT_GENERATION_CHANGED
            elif _aggregate_overflow:
                _recovery_code = AggregateSkipReason.TARGET_ARITHMETIC_OVERFLOW
            else:
                _recovery_code = AggregateSkipReason.PHYSICAL_IDENTITY_MISSING
            # The matcher's evidence from admission: the codes and missing
            # filter columns of the candidates that could not serve.
            _admitted_skips = list(getattr(decision, "admission_skipped_reasons", None) or [])
            _admitted_filter_missing = list(
                getattr(decision, "admission_filter_columns_missing", None) or []
            )
            decision = _owner_ir_logical_query.RouteDecision(
                route_type="source",
                rewritten_query=_fallback_sql,
                source_invalidation=source_invalidation,
                reason=(
                    # R5 finding F4: the generation-guard exception text
                    # carries (schema=... table=...), and this reason reaches
                    # the caller on ExecuteResponse.reason AND in
                    # trace.steps[router].detail -- two channels the embed
                    # withhold does not cover, so interpolating it disclosed a
                    # physical schema and table to an embed session on the
                    # refresh race. The exception is already logged in full;
                    # the reason states the routing FACT without the
                    # identifiers, matching the sibling branch below.
                    (
                        f"Cache artifact "
                        f"{decision.aggregate_id or decision.pocket_id} was not "
                        f"servable at execution time; fell back to source"
                    )
                    if _generation_changed
                    else (
                        "The aggregate's arithmetic overflowed on its storing database; fell back to source"
                    ) if _aggregate_overflow
                    else (
                        f"Routed cache table missing physical table "
                        f"({decision.aggregate_id or decision.pocket_id}); "
                        "fell back to source"
                    )
                ),
                aggregate_id=None,
                pocket_id=None,
                target_dialect=_fallback_source_dialect,
                source_dialect=_fallback_source_dialect,
                security_compiled=_sec_compiled,
                security_rules_applied=decision.security_rules_applied,
                # The aggregate route records the code with any refusals it
                # carried; the pocket route records it in its own field.
                aggregate_skipped_reasons=(
                    [*_admitted_skips, _recovery_code]
                    if decision.route_type == "aggregate" else _admitted_skips or None
                ),
                pocket_skipped_reason=_recovery_code if decision.route_type == "pocket" else None,
                # The matcher's facts for the admitted query, for the miss log.
                required_grain=getattr(decision, "required_grain", None),
                requires_exact_grain=getattr(decision, "requires_exact_grain", None),
                grouped_grain=getattr(decision, "grouped_grain", None),
                required_statistics=getattr(decision, "required_statistics", None),
                filter_columns_missing=_admitted_filter_missing,
            )
            try:
                rows, bytes_processed, columns, chosen_source = await routed_execution.execute_routed_query(bound, decision, db)
            except MeasureUndefinedAtGrainError as inner:
                raise _owner_api_governed_query._undefined_at_grain(inner)
            except ResultTooLargeError as inner:
                await _owner_api_query_failure_log._log_query_failure(
                    db, user_identity, tenant_id, bound, decision, start_ms,
                    "result_too_large", str(inner), persona_id=persona_uuid,
                    client_kind=client_kind, named_query_id=named_query_id,
                    named_query_fallback_reason=named_query_fallback_reason,
                )
                raise HTTPException(
                    status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                    detail=_owner_api_query_contracts._result_too_large_detail(inner),
                )
            except QueryTimeoutError as inner:
                await _owner_api_query_failure_log._log_query_failure(
                    db, user_identity, tenant_id, bound, decision, start_ms,
                    "timeout", str(inner), persona_id=persona_uuid,
                    client_kind=client_kind, named_query_id=named_query_id,
                    named_query_fallback_reason=named_query_fallback_reason,
                )
                raise HTTPException(
                    status_code=status.HTTP_408_REQUEST_TIMEOUT,
                    detail=str(inner),
                )
            except HTTPException as inner:
                # Bug-8524: the source fallback keeps a typed refusal too.
                _error_type, _error_detail = _owner_api_query_failure_log._typed_refusal_log_fields(inner)
                await _owner_api_query_failure_log._log_query_failure(
                    db, user_identity, tenant_id, bound, decision, start_ms,
                    _error_type, _error_detail, persona_id=persona_uuid,
                    client_kind=client_kind, named_query_id=named_query_id,
                    named_query_fallback_reason=named_query_fallback_reason,
                )
                inner._tessallite_failure_logged = True
                raise
            except Exception as inner:
                if _owner_api_source_error_classification._is_missing_relation_error(inner):
                    _mn = _extract_missing_relation_name(inner) or "unknown"
                    _owner_api_query_failure_log.logger.warning(
                        "Source table inaccessible (fallback): %s (model=%s)",
                        _mn, bound.model.slug,
                    )
                    await _owner_api_query_failure_log._log_query_failure(
                        db, user_identity, tenant_id, bound, decision,
                        start_ms, "missing_source_table", _mn,
                        persona_id=persona_uuid, client_kind=client_kind,
                        named_query_id=named_query_id,
                        named_query_fallback_reason=named_query_fallback_reason,
                    )
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                        detail=CLIENT_MESSAGES[SourceFault.OBJECT_MISSING],
                    )
                _owner_api_query_failure_log.logger.error("Source query failed (fallback): %s", inner, exc_info=True)
                rls_scope_failure = _rls_scope_failure(inner, bound, decision)
                error_type = (
                    "row_security_scope" if rls_scope_failure
                    else _owner_api_query_failure_log._source_failure_type(inner)
                )
                await _owner_api_query_failure_log._log_query_failure(
                    db, user_identity, tenant_id, bound, decision, start_ms,
                    error_type, str(inner), persona_id=persona_uuid,
                    client_kind=client_kind, named_query_id=named_query_id,
                    named_query_fallback_reason=named_query_fallback_reason,
                )
                if rls_scope_failure:
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                        detail=row_security_scope_detail(inner, surface="/execute"),
                    )
                if _rls_column_disclosure_guard(inner, getattr(decision, "security_compiled", None)):
                    # Bug-9745: the failing column belongs to the row-security
                    # predicate, so the raw text would disclose a security
                    # rule's internal name. Reuse the typed non-disclosing
                    # contract (Bug-8809): the caller gets the fact and the
                    # remedy, the operator gets the specifics in the log.
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                        detail=row_security_misconfigured_detail(
                            inner, surface="/execute",
                        ),
                    )
                raise HTTPException(
                    status_code=client_status_code(inner),
                    detail=source_error_detail(inner, model_id=getattr(bound.model, "id", None)),
                )
        elif _owner_api_source_error_classification._is_missing_relation_error(e):
            _missing_name = _extract_missing_relation_name(e) or "unknown"
            _owner_api_query_failure_log.logger.warning(
                "Source table inaccessible: %s (model=%s)",
                _missing_name, bound.model.slug,
            )
            await _owner_api_query_failure_log._log_query_failure(
                db, user_identity, tenant_id, bound, decision, start_ms,
                "missing_source_table", _missing_name,
                persona_id=persona_uuid, client_kind=client_kind,
                named_query_id=named_query_id,
                named_query_fallback_reason=named_query_fallback_reason,
            )
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=CLIENT_MESSAGES[SourceFault.OBJECT_MISSING],
            )
        else:
            _owner_api_query_failure_log.logger.error("Source query failed: %s", e, exc_info=True)
            rls_scope_failure = _rls_scope_failure(e, bound, decision)
            error_type = (
                "row_security_scope" if rls_scope_failure
                else _owner_api_query_failure_log._source_failure_type(e)
            )
            await _owner_api_query_failure_log._log_query_failure(
                db, user_identity, tenant_id, bound, decision, start_ms,
                error_type, str(e), persona_id=persona_uuid,
                client_kind=client_kind, named_query_id=named_query_id,
                named_query_fallback_reason=named_query_fallback_reason,
            )
            if rls_scope_failure:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail=row_security_scope_detail(e, surface="/execute"),
                )
            if _rls_column_disclosure_guard(e, getattr(decision, "security_compiled", None)):
                # Bug-9745: see the fallback branch above.
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail=row_security_misconfigured_detail(e, surface="/execute"),
                )
            raise HTTPException(status_code=client_status_code(e), detail=source_error_detail(e, model_id=getattr(bound.model, "id", None)))
    elapsed_ms = int((time.monotonic() - start_ms) * 1000)


    if not deferred:
        _pending_credit = getattr(decision, "pending_hit_credit", None)
        if _pending_credit is not None and shared_query_log_client_kinds.is_optimizer_workload(
            client_kind=client_kind,
            route_type=decision.route_type,
        ):
            await _owner_routing_aggregate_matcher.record_aggregate_hit(_pending_credit, db)

        await query_success_log.record_query_success(
            db,
            bound=bound,
            decision=decision,
            elapsed_ms=elapsed_ms,
            rows_returned=len(rows),
            bytes_processed=bytes_processed,
            user_identity=user_identity,
            tenant_id=tenant_id,
            persona=persona,
            client_kind=client_kind,
            # The router marks an explicit source route ``log_miss=False`` because
            # aggregate/pocket matching was deliberately bypassed.  Preserve that
            # consumer-side contract here, including the NQ live fallback, so the
            # attribution fix observes the existing QueryLog without creating an
            # actionable QueryMissLog row for a Named Query.
            log_miss=getattr(decision, "log_miss", True),
            named_query_id=named_query_id,
            named_query_fallback_reason=named_query_fallback_reason,
            columns=columns,
            chosen_source=chosen_source,
        )

    return rows, bytes_processed, columns, chosen_source, elapsed_ms, decision


async def execute_deferred_observation(
    *,
    bound: BoundQuery,
    decision: RouteDecision,
    db: AsyncSession,
    user_identity: str,
    tenant_id: str,
    persona: Any | None = None,
    client_kind: Optional[str] = None,
) -> DeferredExecutionEvidence:
    """Execute an already-bound/routed child without parent acknowledgement.

    Binding, persona/security proof, routing, and rewrite stay owned by the
    existing caller-controlled pipeline. This adapter only selects the
    evidence-only observation mode and packages the typed result for a later
    parent receipt; it has no parser, binder, router, source, or HTTP path of
    its own.
    """
    rows, bytes_processed, columns, chosen_source, elapsed_ms, decision = (
        await execute_with_observation(
            bound=bound,
            decision=decision,
            db=db,
            user_identity=user_identity,
            tenant_id=tenant_id,
            persona=persona,
            client_kind=client_kind,
            named_query_id=None,
            named_query_fallback_reason=None,
            deferred=True,
        )
    )
    step_id = str(_owner_uuid.uuid4())
    decision.step_id = step_id
    receipt_draft = _owner_api_composite_execution._best_effort_operand_receipt_draft(
        bound=bound,
        decision=decision,
        tenant_id=tenant_id,
        user_identity=user_identity,
        elapsed_ms=elapsed_ms,
        rows_returned=len(rows),
        bytes_processed=bytes_processed,
        columns=columns,
        chosen_source=chosen_source,
        persona=persona,
        client_kind=client_kind,
        step_id=step_id,
    )
    return DeferredExecutionEvidence(
        bound=bound,
        decision=decision,
        rows=tuple(dict(row) for row in rows),
        columns=tuple(columns),
        chosen_source=chosen_source,
        bytes_processed=int(bytes_processed),
        elapsed_ms=int(elapsed_ms),
        persona=persona,
        receipt_draft=receipt_draft,
        tenant_id=tenant_id,
        freshness=await query_result_freshness._result_freshness(decision, db, model_id=bound.model.id),
    )
