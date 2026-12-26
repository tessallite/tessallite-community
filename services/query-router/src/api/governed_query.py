"""Governed query preparation and routing: bind, row security, fact-group selection and the route decision (Bug-10470: split out of ``routes``)."""
from __future__ import annotations

import time
import uuid
from typing import Any
from collections.abc import Awaitable, Callable
from typing import Optional

from fastapi import HTTPException
from fastapi import status
from sqlalchemy.ext.asyncio import AsyncSession
from src.ir.logical_query import BoundQuery
from src.rewrite.dialect_resolution import touched_source_ids

from shared.auth.middleware import CurrentUser
from shared.error_sanitizer import client_status_code
from shared.security.predicate_compiler import SecurityColumnOwner
from src.api._sql_disclosure import row_security_misconfigured_detail
from src.api._sql_disclosure import source_error_message
from src.api.field_surface_build import count_check as _count_field_surface_check
from src.api.query_contracts import DeployedSnapshotConflict
from src.api.error_detail import client_bind_error_detail
from src.api.query_contracts import GovernedQueryPreparation
from src.ir.logical_query import CrossModelNotResolvedError
from src.ir.logical_query import DeployedSnapshotUnavailableError
from src.ir.logical_query import LogicalQuery
from src.ir.logical_query import MeasureUndefinedAtGrainError
from src.ir.logical_query import ModelNotDeployedError
from src.ir.logical_query import NoAggregateMatchError
from src.ir.logical_query import RouteDecision
from src.ir.logical_query import SemanticBindingError
from src.ir.logical_query import UnsupportedSQL
from src.parsing.sql_parser import GroupByError
from src.rewrite.query_rewriter import dialect_to_connector
from src.routing.router import _effective_force_route
from src.security import CompiledPredicate
from src.security import Principal
from src.security import RowSecurityCompileError



RLS_CROSS_SOURCE_MAPPING_ERROR_TYPE = "rls_cross_source_mapping"


async def _validate_cross_source_user_mapping_compatibility(
    bound: BoundQuery,
    db: AsyncSession,
    compiled_rls: CompiledPredicate | None,
) -> None:
    """Reject RLS mapping sources that cannot execute with the query's fact source.

    Shared by ordinary serving and publication replay. Keep the admission
    verdict identical: incompatible and indeterminable source scopes both fail
    closed with the normal 422 contract; same-source/compatible mappings pass.
    """
    if (
        compiled_rls is None
        or not _owner_src_security.has_active_rules(compiled_rls)
        or not compiled_rls.mapping_source_ids
    ):
        return

    fact_source_ids = await touched_source_ids(
        db, bound, security_column_owners=compiled_rls.security_column_owners,
    )
    if not fact_source_ids:
        # The model's sources are those of its deployed tables, never of
        # draft table rows. Without a deployed shape they stay unknown and
        # the refusal below applies.
        shape = getattr(bound, "deployed_shape", None)
        fact_source_ids = {
            table.get("source_id")
            for table in (getattr(shape, "tables_by_id", None) or {}).values()
            if table.get("source_id") is not None
        }
    if fact_source_ids:
        fact_source_tokens = {str(value) for value in fact_source_ids}
        bad_sources = [
            source_id for source_id in compiled_rls.mapping_source_ids
            if str(source_id) not in fact_source_tokens
        ]
        if bad_sources:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail={
                    "message": (
                        "A row-level security rule on this model uses "
                        "a user-mapping table that lives on a different "
                        "source connection than the query's fact tables. "
                        "The mapping subquery cannot execute on the fact "
                        "connection. Move the mapping table to the same "
                        "source, or reconfigure the rule."
                    ),
                    "error_type": RLS_CROSS_SOURCE_MAPPING_ERROR_TYPE,
                },
            )
        return

    raise HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        detail={
            "message": (
                "A row-level security rule on this model uses "
                "a user-mapping table, but the fact source "
                "connection could not be determined for this "
                "query shape. Ensure the model has at least one "
                "fact table with a configured source connection."
            ),
            "error_type": RLS_CROSS_SOURCE_MAPPING_ERROR_TYPE,
        },
    )


async def _compile_bound_row_security(
    bound: Any, db: AsyncSession, principal: Principal | None,
) -> CompiledPredicate | None:
    """Compile the same physical-owner requirements before group selection."""
    if principal is None:
        return None
    from src.semantic.snapshot_resolver import row_security_binding_scope
    scope = row_security_binding_scope(
        bound, getattr(bound.logical_query, "composed_fact_group_id", None), model_label=bound.model.id,
    )
    target_dialect = await _owner_rewrite_query_rewriter.resolve_target_dialect_for_bound(db, bound)
    return await _owner_src_security.compile_row_security(
        bound.model.id, principal, db,
        connector=dialect_to_connector(target_dialect),
        **({"model_scope": scope} if scope is not None else {}),
    )


def _effective_security_column_owners(
    compiled: CompiledPredicate | None, persona: Any | None,
) -> tuple[SecurityColumnOwner, ...]:
    if not _owner_src_security.has_active_rules(compiled) or bool(getattr(persona, "bypass_row_security", False)):
        return ()
    return compiled.security_column_owners


async def select_governed_fact_group(
    bound: Any, db: AsyncSession, *, principal: Principal | None,
    persona: Any | None, model_id: Any,
    requested_fact_group_id: str | None = None,
) -> CompiledPredicate | None:
    """Bug-10522: the governed FactGroup selection for a query bound with
    ``defer_fact_group_selection=True`` and already persona-gated: compile
    the caller's row security, then select the group with its ownership and
    population proof. Returns the compiled row security. Raises
    ``RowSecurityCompileError`` or ``SemanticBindingError`` for the caller to
    map to its surface."""
    from copy import copy
    from src.semantic.snapshot_resolver import _fact_group_candidates_for_bound_query

    bound.workload_principal = principal
    label = getattr(bound.model, "display_name", None) or model_id
    candidates = _fact_group_candidates_for_bound_query(
        bound, model_label=label, requested_fact_group_id=requested_fact_group_id,
    )
    if candidates is None:
        compiled_rls = await _compile_bound_row_security(bound, db, principal)
        await _owner_semantic_snapshot_resolver.select_governed_fact_group_for_bound_query(
            bound, db, model_label=label,
            security_column_owners=_effective_security_column_owners(compiled_rls, persona),
            requested_fact_group_id=requested_fact_group_id,
        )
        return compiled_rls
    policies = {}
    for group_id in sorted(candidates):
        candidate = copy(bound)
        candidate.logical_query = copy(bound.logical_query)
        candidate.logical_query.composed_fact_group_id = group_id
        policies[group_id] = await _compile_bound_row_security(candidate, db, principal)
    bypass = bool(getattr(persona, "bypass_row_security", False))
    selected = await _owner_semantic_snapshot_resolver.select_governed_fact_group_for_bound_query(
        bound, db,
        model_label=label,
        row_security_by_group={key: None if bypass else value for key, value in policies.items()},
        requested_fact_group_id=requested_fact_group_id,
    )
    return policies.get(selected)


class GovernedPreparationError(Exception):
    """Keep the failing stage so each adapter retains its refusal contract."""

    def __init__(self, stage: str, cause: Exception, bound: Any, persona: Any) -> None:
        self.stage = stage
        self.cause = cause
        self.bound = bound
        self.persona = persona
        super().__init__(str(cause))


async def bind_composition_fields(
    model: Any, names: list[str], db: AsyncSession, *, persona: Any | None,
    alignment_names: list[str] | None = None,
) -> None:
    """Bind home measures and alignment keys without selecting a FactGroup."""
    _count_field_surface_check()
    query = LogicalQuery(
        model_id=str(model.id), protocol="jdbc", raw_query="",
        requested_measures=names, requested_dimensions=alignment_names or [], filters=[], grain=[],
        order_by=[], limit=None, offset=None, query_fingerprint="composed-home-fields",
        bind_composed_dimensions=bool(alignment_names),
    )
    try:
        await _owner_security_persona_gate.bind_query_with_persona_surface(
            query, db, persona=persona, defer_fact_group_selection=True,
        )
    except (DeployedSnapshotUnavailableError, ModelNotDeployedError):
        raise
    except SemanticBindingError as exc:
        raise HTTPException(
            status_code=422,
            detail=client_bind_error_detail(exc),
        ) from exc


async def _prepare_governed_stages(
    logical_query: LogicalQuery,
    db: AsyncSession,
    *,
    model_id: Any,
    principal: Principal | None,
    persona: Any | None,
    persona_id: Any = None,
    requested_fact_group_id: str | None = None,
    binding_options: dict[str, Any] | None = None,
    after_bind: Callable[[Any, Any], Awaitable[bool | None]] | None = None,
    before_group_selection: Callable[[Any, Any], Awaitable[None]] | None = None,
) -> GovernedQueryPreparation:
    """Own the fixed bind/persona/default-filter/group-selection ordering.

    The two callbacks retain caller-owned checks and query augmentation at
    their existing boundaries. Only member discovery can finish after bind
    when no dimensions resolved. No response formatting or source I/O occurs.
    """
    stage = "bind"
    bound = None
    try:
        if persona is None and persona_id:
            stage = "persona"
            persona = await _owner_security_persona_gate.load_persona(
                db, model_id=model_id, persona_id=persona_id,
            )
            stage = "bind"
        bound = await _owner_security_persona_gate.bind_query_with_persona_surface(
            logical_query, db, persona=persona, defer_fact_group_selection=True,
            **(binding_options or {}),
        )
        stage = "after_bind"
        if after_bind is not None and await after_bind(bound, persona) is False:
            return GovernedQueryPreparation(
                logical_query=logical_query, bound=bound, persona=persona,
                field_compatibility=None, compiled_rls=None, rls_policy_hash="",
            )
        stage = "default_filters"
        merged_defaults = (
            _owner_security_persona_gate.merge_default_filters(persona, bound) if persona is not None else []
        )
        stage = "augmentation"
        if before_group_selection is not None:
            await before_group_selection(bound, persona)
        stage = "fact_group"
        compiled_rls = await select_governed_fact_group(
            bound, db, principal=principal, persona=persona, model_id=model_id,
            requested_fact_group_id=requested_fact_group_id,
        )
    except Exception as cause:
        raise GovernedPreparationError(stage, cause, bound, persona) from cause
    return GovernedQueryPreparation(
        logical_query=logical_query, bound=bound, persona=persona,
        field_compatibility=None, compiled_rls=compiled_rls, rls_policy_hash="",
        persona_defaults_applied=bool(merged_defaults),
    )


async def _prepare_governed_query(
    logical_query: LogicalQuery,
    body: _owner_api_query_contracts.ExecuteRequest,
    db: AsyncSession,
    *,
    principal: Principal | None,
    persona_id: Optional[str],
    persona: Any | None,
    user_identity: str,
    tenant_id: str,
    current_user: CurrentUser | None = None,
    named_query_id: uuid.UUID | None = None,
    named_query_fallback_reason: str | None = None,
    read_only: bool = False,
    include_hidden: bool = False,
    preparation_memo: Any = None,
) -> GovernedQueryPreparation:
    """Bind one parsed query through the ordinary live governance path.

    Execution, Explain and selected semantic-program operands call this
    helper. It owns no composition policy and performs no source execution;
    its output is the exact bound/security state needed by the shared router.
    """
    _count_field_surface_check()
    try:
        prepared = await _prepare_request_stages(
            logical_query, body, db, principal=principal,
            persona=persona, persona_id=persona_id, current_user=current_user,
            binding_options={"include_hidden": include_hidden, "preparation_memo": preparation_memo}
            if read_only else None,
        )
    except GovernedPreparationError as failure:
        e = failure.cause
        if failure.stage == "bind":
            if isinstance(e, DeployedSnapshotUnavailableError):
                raise DeployedSnapshotConflict(str(e)) from e
            if isinstance(e, ModelNotDeployedError):
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e)) from e
            if isinstance(e, CrossModelNotResolvedError):
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail={"message": str(e), "error_type": "cross_model_not_resolved"},
                ) from e
            if isinstance(e, GroupByError):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=_owner_api_field_compatibility._client_parse_error_detail(e),
                ) from e
            if isinstance(e, SemanticBindingError):
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail=client_bind_error_detail(e),
                ) from e
        if failure.stage == "fact_group":
            if principal is not None and isinstance(e, RowSecurityCompileError):
                if not read_only:
                    await _owner_api_query_failure_log._log_query_failure(
                        db, user_identity, tenant_id, failure.bound, None, time.monotonic(),
                        "row_security_misconfigured", str(e),
                        persona_id=failure.persona.id if failure.persona is not None else None,
                        client_kind=body.client_kind, named_query_id=named_query_id,
                        named_query_fallback_reason=named_query_fallback_reason,
                    )
                mapped = HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail=row_security_misconfigured_detail(e, surface="/explain" if read_only else "/execute"),
                )
                mapped._tessallite_failure_logged = not read_only  # type: ignore[attr-defined]
                raise mapped from e
            if isinstance(e, SemanticBindingError):
                raise HTTPException(status_code=422, detail=client_bind_error_detail(e)) from e
        raise e

    return await admit_governed_preparation(
        prepared, body, db, principal=principal, current_user=current_user,
    )


async def _prepare_request_stages(
    logical_query: LogicalQuery,
    body: _owner_api_query_contracts.ExecuteRequest,
    db: AsyncSession,
    *,
    principal: Principal | None,
    persona: Any | None,
    persona_id: Any,
    current_user: CurrentUser | None,
    binding_options: dict[str, Any] | None = None,
) -> GovernedQueryPreparation:
    """The governed stages for one query request, with the request's own
    augmentation (caption columns, grouping sets) before group selection.

    Execute, Explain and Validate run exactly these stages; each maps a
    ``GovernedPreparationError`` to its own response.
    """
    logical_query.requested_fact_group_hint = body.requested_group_for(body.model_id)
    from shared.workload_binding import WorkloadCaller

    async def after_bind(bound, _persona):
        bound.workload_caller = WorkloadCaller.from_user(current_user)

    async def before_group_selection(bound, prepared_persona):
        if body.caption_dimensions:
            await _owner_api_discover_members._augment_execute_with_caption_columns(
                bound, db, body.caption_dimensions, persona=prepared_persona,
            )
        _owner_api_query_parameters._apply_grouping_sets(body, bound)

    return await _prepare_governed_stages(
        logical_query, db, model_id=body.model_id, principal=principal,
        persona=persona, persona_id=persona_id,
        requested_fact_group_id=body.requested_group_for(body.model_id),
        binding_options=binding_options,
        after_bind=after_bind, before_group_selection=before_group_selection,
    )


class FieldCompatibilityRefusal(HTTPException):
    """The selected measures and dimensions cannot be combined (422).

    Carries the feedback so Validate can return it in its body; every other
    caller sees the ordinary 422 refusal.
    """

    def __init__(self, feedback: _owner_api_query_contracts.FieldCompatibilityFeedback) -> None:
        super().__init__(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=_owner_api_field_compatibility._compatibility_error_detail(feedback),
        )
        self.feedback = feedback


async def admit_governed_preparation(
    prepared: GovernedQueryPreparation,
    body: _owner_api_query_contracts.ExecuteRequest,
    db: AsyncSession,
    *,
    principal: Principal | None,
    current_user: CurrentUser | None,
) -> GovernedQueryPreparation:
    """The admission decision after the governed stages, shared by Execute,
    Explain and Validate so Validate never refuses what Execute would run.

    Checks the row-security mapping source, field compatibility over the
    selected group and the requested point in time. Raises
    ``FieldCompatibilityRefusal`` or a 422 ``HTTPException`` for a refusal.
    """
    bound, persona = prepared.bound, prepared.persona
    compiled_rls = prepared.compiled_rls if principal is not None else None
    rls_policy_hash = ""
    if principal is not None and compiled_rls is not None and _owner_src_security.has_active_rules(compiled_rls):
        rls_policy_hash = compiled_rls.policy_hash
        await _validate_cross_source_user_mapping_compatibility(bound, db, compiled_rls)

    from src.rewrite.fact_grain_sql import selected_group_requires_exact_grain

    field_compatibility = None
    if _effective_force_route(bound, body.force_route) != "raw":
        field_compatibility = await _owner_api_field_compatibility._evaluate_bound_field_compatibility(
            bound,
            db,
            include_hidden=_compatibility_hidden_access(body, persona, current_user),
            exact_source_group=(body.force_route in (None, "source") and selected_group_requires_exact_grain(bound)),
        )
        if (
            field_compatibility is not None
            and field_compatibility.status == "incompatible"
        ):
            raise FieldCompatibilityRefusal(field_compatibility)

    from shared.saved_result_legality import parse_requested_freshness

    try:
        bound.requested_freshness = parse_requested_freshness(
            None
            if body.requested_freshness is None
            else body.requested_freshness.model_dump(mode="json")
        )
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(e),
        ) from e

    return GovernedQueryPreparation(
        logical_query=prepared.logical_query,
        bound=bound,
        persona=persona,
        field_compatibility=field_compatibility,
        compiled_rls=compiled_rls,
        rls_policy_hash=rls_policy_hash,
        persona_defaults_applied=prepared.persona_defaults_applied,
    )



def _refuse_unprovable_freshness(bound: Any, decision: RouteDecision) -> RouteDecision:
    """Revival plan Lane 7: one freshness rule for every route. Aggregates and
    pockets are judged by their matchers; every other route reads the source
    live and is judged here by the same rule (an unproven AS_OF is refused
    rather than answered with current data)."""
    if decision.route_type in ("aggregate", "pocket"):
        return decision
    from shared.saved_result_legality import evaluate_live_source_freshness

    verdict = evaluate_live_source_freshness(getattr(bound, "requested_freshness", None))
    if not verdict.ok:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "message": (
                    "The requested point in time cannot be proven: no saved result "
                    "holds data as of that moment, and the source can only be read "
                    "as it is now."
                ),
                "error_type": "freshness_unprovable",
                "reason": verdict.reason,
            },
        )
    return decision


async def _route_prepared_query(
    preparation: GovernedQueryPreparation,
    body: _owner_api_query_contracts.ExecuteRequest,
    db: AsyncSession,
    *,
    principal: Principal | None,
    user_identity: str,
    tenant_id: str,
    named_query_id: uuid.UUID | None = None,
    named_query_fallback_reason: str | None = None,
    read_only: bool = False,
) -> RouteDecision:
    """Route one shared governed preparation with ordinary error mapping."""
    bound = preparation.bound
    persona = preparation.persona
    route_start_ms = time.monotonic()
    try:
        decision = _refuse_unprovable_freshness(bound, await _owner_routing_router.route_query(
            bound,
            db,
            principal=principal,
            force_route=body.force_route,
            persona=persona,
            row_security=preparation.compiled_rls,
            **({"render_dialect": "postgres" if body.canonical_sql else None}
               if read_only else {}),
        ))
        return decision
    except NoAggregateMatchError as e:
        _owner_api_query_failure_log.logger.info("Forced query route refused: %s", e)
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "message": (
                    f"The requested {body.force_route} route could not serve this query. "
                    "Remove force_route to let the router select a route."
                ),
                "error_type": "no_aggregate_match",
            },
        ) from e
    except (UnsupportedSQL, _owner_shared_sqlglot_compat.ExactQuantileUnavailable) as e:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"message": str(e), "error_type": "feature_not_supported", "sqlstate": getattr(e, "sqlstate", "0A000")},
        )
    except RowSecurityCompileError as e:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=row_security_misconfigured_detail(e, surface="/explain" if read_only else "/execute"),
        )
    except DeployedSnapshotUnavailableError as e:
        raise DeployedSnapshotConflict(str(e))
    except MeasureUndefinedAtGrainError as e:
        # The same 422 and message as before, now typed: the named measures
        # have no value at this grain. Raised by the rewrite, after binding and
        # every security check, so it never stands in for a refusal.
        raise _undefined_at_grain(e)
    except SemanticBindingError as e:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=client_bind_error_detail(e),
        ) from e
    except ValueError as e:
        if read_only:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(e)) from e
        if type(e) is not ValueError:
            # A typed refusal (binding, named query, ...) is written for the
            # caller and keeps its text.
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(e))
        # A plain ValueError is an internal planning failure whose text can
        # name physical columns, joins or row-security internals: the caller
        # gets a fixed message, the log and the query-failure record keep the
        # cause (as the parse stage does).
        _owner_api_query_failure_log.logger.error("Routing/rewrite planning failed: %s", e, exc_info=True)
        await _owner_api_query_failure_log._log_query_failure(
            db, user_identity, tenant_id, bound, None, route_start_ms,
            "routing_error", str(e),
            persona_id=persona.id if persona is not None else None,
            client_kind=body.client_kind,
            named_query_id=named_query_id,
            named_query_fallback_reason=named_query_fallback_reason,
        )
        _mapped = HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=_QUERY_PLANNING_FAILED_DETAIL,
        )
        _mapped._tessallite_failure_logged = True  # type: ignore[attr-defined]
        raise _mapped
    except HTTPException:
        raise
    except Exception as e:
        if read_only:
            raise
        from src.drill.semantic_builder import DrillSemanticError

        if isinstance(e, DrillSemanticError):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"error_code": e.error_code, "detail": str(e)},
            ) from e
        _owner_api_query_failure_log.logger.error("Routing/rewrite failed: %s", e, exc_info=True)
        await _owner_api_query_failure_log._log_query_failure(
            db, user_identity, tenant_id, bound, None, route_start_ms,
            "routing_error", str(e),
            persona_id=persona.id if persona is not None else None,
            client_kind=body.client_kind,
            named_query_id=named_query_id,
            named_query_fallback_reason=named_query_fallback_reason,
        )
        _mapped = HTTPException(
            status_code=client_status_code(e),
            detail=source_error_message(e, model_id=getattr(bound.model, "id", None)),
        )
        _mapped._tessallite_failure_logged = True  # type: ignore[attr-defined]
        raise _mapped



_QUERY_PLANNING_FAILED_DETAIL = (
    "The query could not be planned for this model. The details have been "
    "recorded in the query log for your administrator."
)

def _undefined_at_grain(error: _owner_ir_logical_query.MeasureUndefinedAtGrainError) -> _owner_fastapi.HTTPException:
    """The typed "no value at this grain" answer (422)."""
    return _owner_fastapi.HTTPException(
        status_code=_owner_fastapi.status.HTTP_422_UNPROCESSABLE_CONTENT,
        detail={
            "message": str(error),
            "error_type": error.error_type,
            "measures": list(error.measures),
            "cause": error.cause,
        },
    )

def _compatibility_hidden_access(
    body: _owner_api_query_contracts.ExecuteRequest, persona: _owner_typing.Any | None, current_user: _owner_typing.Any | None,
) -> bool:
    """Only a resolved Technical persona or trusted refresh service sees hidden diagnostics."""
    if _owner_security_persona_gate.persona_includes_hidden(persona):
        return True
    return bool(
        body.include_hidden
        and isinstance(current_user, _owner_auth_middleware.CurrentServiceUser)
        and _owner_auth_service_principal.SCOPE_POCKET_REFRESH in current_user.service_scopes
    )

import fastapi as _owner_fastapi
import shared.auth.middleware as _owner_auth_middleware
import shared.auth.service_principal as _owner_auth_service_principal
import shared.sqlglot_compat as _owner_shared_sqlglot_compat
import src.api.discover_members as _owner_api_discover_members
import src.api.field_compatibility as _owner_api_field_compatibility
import src.api.query_contracts as _owner_api_query_contracts
import src.api.query_failure_log as _owner_api_query_failure_log
import src.api.query_parameters as _owner_api_query_parameters
import src.ir.logical_query as _owner_ir_logical_query
import src.rewrite.query_rewriter as _owner_rewrite_query_rewriter
import src.routing.router as _owner_routing_router
import src.security as _owner_src_security
import src.security.persona_gate as _owner_security_persona_gate
import src.semantic.snapshot_resolver as _owner_semantic_snapshot_resolver
import typing as _owner_typing


def validate_jdbc_relation_scopes(body: _owner_api_query_contracts.ExecuteRequest, *, trusted_gateway: bool) -> None:
    """Admit one consistent catalogue scope before any JDBC query can bind."""
    if body.jdbc_relation_scopes is None:
        return
    if body.protocol != "jdbc" or not trusted_gateway:
        raise HTTPException(status_code=403, detail="JDBC relation scope requires gateway context")

    from sqlglot import exp, parse_one
    from sqlglot.errors import SqlglotError
    from src.rewrite.model_scope import physical_table_nodes

    try:
        relations = physical_table_nodes(parse_one(body.raw_query, read="postgres"))
    except SqlglotError as exc:
        raise HTTPException(status_code=422, detail="Cannot resolve JDBC relation scopes") from exc

    scopes = body.jdbc_relation_scopes
    folded_scopes = {name.casefold(): scope for name, scope in scopes.items()}
    names = {
        "@" + table.this.name if isinstance(table.this, exp.Parameter) else table.name
        for table in relations
    }
    selected = (str(body.model_id), body.persona_id, body.include_hidden)
    resolved = {scopes.get(name, folded_scopes.get(name.casefold())) for name in names}
    if resolved - {None, selected} or (len(names) > 1 and None in resolved):
        raise HTTPException(
            status_code=422,
            detail={
                "message": "A JDBC statement must use relations from one model and persona scope.",
                "sqlstate": "0A000",
            },
        )
