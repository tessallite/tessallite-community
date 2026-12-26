"""Plan a governed query and produce its explain response without executing it."""
from __future__ import annotations

from datetime import timezone
from typing import Any, Optional

import sqlglot
from fastapi import HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

import src.api.complex_query_execution as complex_query_execution
import src.api.composed_query as composed_query
import src.api.field_compatibility as _owner_api_field_compatibility
import src.api.field_surface as _owner_api_field_surface
import src.api.governed_query as _owner_api_governed_query
import src.api.query_contracts as _owner_api_query_contracts
import src.api.query_failure_log as _owner_api_query_failure_log
import src.api.query_parameters as _owner_api_query_parameters
import src.api.query_trace as query_trace
from shared.auth.middleware import CurrentServiceUser, CurrentUser
from shared.auth.service_principal import SCOPE_POCKET_REFRESH
from shared.named_query.population_contract import NQ_CANONICAL_DIALECT, NQ_POPULATION_CONTRACT_VERSION
from shared.source_snapshot import SourceMoment
from src.api.error_detail import client_bind_error_detail
from src.api.field_surface import _field_surface_from_bound
from src.api.filter_contract import SemanticMeasureFilter, build_logical_measure_filters
from src.api.named_query_execution import resolve_named_query_definition
from src.api.query_contracts import ExecuteRequest, ExplainResponse, PipelineTrace
from src.ir.logical_query import BoundQuery, LogicalQuery, SemanticBindingError
from src.parsing.sql_parser import GroupByError, SyntaxErrorInSQL
from src.routing.named_query_resolver import named_query_reference
from src.routing.pocket_population_predicates import creator_population_record
from src.security import Principal


async def _handle_explain(
    body: ExecuteRequest,
    db: AsyncSession,
    principal: Principal | None = None,
    persona_id: Optional[str] = None,
    persona: Any | None = None,
    include_hierarchy_surface: bool = False,
    include_bound_field_surface: bool = False,
    join_key_deployed_version_id: str | None = None,
    current_user: CurrentUser | None = None,
    include_trace: bool = True,
    measure_filters: list[SemanticMeasureFilter] | None = None,
    saved_item_model_slug: str | None = None,
    star_expanded_projection: bool = False,
    named_object_bearer: str = "",
    admitted_query: LogicalQuery | None = None,
) -> ExplainResponse:
    bearer = named_object_bearer or getattr(current_user, "raw_token", "") or ""
    # Bind model parameters before parse (F-029-01), same as execute.
    await _owner_api_query_parameters._bind_query_parameters(
        body, db, persona_id, persona=persona, principal=principal,
        bearer=bearer,
        # Bug-9893: /explain plans, it never executes — so a named list whose
        # stored membership is inadmissible for this caller is refused here
        # rather than re-evaluated (and never printed into the plan).
        allow_live_named_list_evaluation=False,
    )
    if saved_item_model_slug is not None:
        from shared.semantic.saved_item_sql import saved_sql_reads_only_model

        reference = named_query_reference(
            body.raw_query, _owner_api_query_parameters._input_dialect(body),
        )
        if reference is not None:
            definition = await resolve_named_query_definition(
                db, body, reference.name, persona=persona, principal=principal,
                bearer=bearer,
            )
            # The stored definition is canonical SQL, whatever dialect the
            # outer reference was written in.
            body = body.model_copy(update={
                "raw_query": definition.definition_sql, "dialect": NQ_CANONICAL_DIALECT,
            })
            await _owner_api_query_parameters._bind_query_parameters(
                body, db, persona_id, persona=persona, principal=principal,
                bearer=bearer,
                allow_live_named_list_evaluation=False,
            )
        if not saved_sql_reads_only_model(body.raw_query, saved_item_model_slug):
            raise HTTPException(status_code=422, detail="Saved query reads outside the model")

    try:
        logical_query = (
            _owner_api_query_parameters._parse(body, admitted_query=admitted_query)
            if admitted_query is not None else _owner_api_query_parameters._parse(body)
        )
        if star_expanded_projection:
            logical_query.star_expanded = True
        if measure_filters:
            logical_query.measure_filters = build_logical_measure_filters(measure_filters)
    except HTTPException:
        raise
    except GroupByError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=_owner_api_field_compatibility._client_parse_error_detail(e),
        )
    except SyntaxErrorInSQL as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=_owner_api_field_compatibility._client_parse_error_detail(e),
        )
    except SemanticBindingError as e:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=client_bind_error_detail(e),
        ) from e
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=_owner_api_field_compatibility._client_parse_error_detail(e),
        )
    except Exception:
        # Bug-6553: non-parse exceptions are server faults -> 500.
        _owner_api_query_failure_log.logger.exception("Unexpected error during query parse (explain)")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Internal server error during query parse",
        )

    if current_user is not None and not logical_query.measure_filters:
        if await composed_query._is_independent_totals_request(body, logical_query, db, persona):
            parts = [
                await _handle_explain(
                    part, db, principal=principal, persona_id=persona_id, persona=persona,
                    current_user=current_user, include_trace=include_trace,
                    saved_item_model_slug=saved_item_model_slug,
                    named_object_bearer=named_object_bearer,
                )
                for part in await composed_query._independent_total_requests(body, logical_query, db, persona)
            ]
            return ExplainResponse(
                route_type="composite", aggregate_id=None,
                reason="Side-by-side governed grand totals",
                requested_measures=list(logical_query.requested_measures),
                requested_dimensions=[], grain=[], query_fingerprint=logical_query.query_fingerprint,
                security_rules_applied=sorted({rule for part in parts for rule in part.security_rules_applied}),
                composition_steps=[{
                    "model_id": body.model_id,
                    "measure": part.requested_measures[0] if part.requested_measures else None,
                    "route_type": part.route_type,
                    "reason": part.reason,
                    "rewritten_query": part.rewritten_query,
                    "security_rules_applied": part.security_rules_applied,
                } for part in parts],
            )
        _, composed = await composed_query._prepare_composed_request(
            body, logical_query, db,
            principal=principal, current_user=current_user,
            service_scope_verified=True,
            user_identity=principal.user_identity if principal is not None else current_user.email,
            tenant_id=current_user.tenant_id, persona=persona,
        )
        if composed is not None:
            if saved_item_model_slug is not None and (
                not composed.operands or not all(operand.unrestricted_population for operand in composed.operands)
            ):
                raise HTTPException(status_code=403, detail="Shared definition requires unrestricted row access")
            return ExplainResponse(
                route_type="composite", aggregate_id=None, pocket_id=None,
                reason="Governed composition of separately prepared model operands",
                rewritten_query=None,
                requested_measures=list(logical_query.requested_measures or []),
                requested_dimensions=list(logical_query.requested_dimensions or []),
                grain=list(logical_query.grain or []),
                query_fingerprint=logical_query.query_fingerprint,
                security_rules_applied=sorted({
                    rule for operand in composed.operands
                    if not operand.non_conformed
                    for rule in _owner_api_query_contracts._security_rule_ids(operand.decision)
                }),
                composition_steps=[
                    {
                        "model_id": operand.model_id,
                        "measure": operand.measure_name,
                        "route_type": operand.decision.route_type,
                        "reason": operand.decision.reason,
                        "aggregate_skipped_reasons": list(
                            getattr(operand.decision, "aggregate_skipped_reasons", None) or []
                        ),
                        "rewritten_query": operand.decision.rewritten_query,
                        "security_rules_applied": _owner_api_query_contracts._security_rule_ids(operand.decision),
                    }
                    for operand in composed.operands
                    if not operand.non_conformed
                ],
            )

    # Tessallite's own aggregate build is not a user query (a query is a user
    # request, rules-of-engagement 2026-10-17), so its internal identity may
    # bind the explicitly hidden source columns it names when it asks. No user
    # token can reach this: only the internal refresh code mints the scope.
    is_internal_refresh_service = bool(
        isinstance(current_user, CurrentServiceUser)
        and SCOPE_POCKET_REFRESH in current_user.service_scopes
    )
    internal_build_hidden = bool(body.include_hidden and is_internal_refresh_service)
    internal_historical_read_as_of = (
        SourceMoment(
            body.historical_read_as_of.astimezone(timezone.utc),
            None if body.historical_read_commits is None
            else {tuple(entry.table): entry.committed_at for entry in body.historical_read_commits},
        )
        if (
            is_internal_refresh_service
            and not body.canonical_sql
            and body.historical_read_as_of is not None
            and body.historical_read_as_of.tzinfo is not None
        )
        else None
    )
    # The same preparation/route owner serves execution and read-only plans.
    user_identity = principal.user_identity if principal is not None else getattr(current_user, "email", "")
    tenant_id = getattr(current_user, "tenant_id", "")
    preparation = await _owner_api_governed_query._prepare_governed_query(
        logical_query, body, db, principal=principal, persona_id=persona_id, persona=persona,
        user_identity=user_identity, tenant_id=tenant_id, current_user=current_user,
        read_only=True, include_hidden=internal_build_hidden,
        preparation_memo=_owner_api_field_compatibility.request_preparation_memo.get() if not include_trace else None,
    )
    if saved_item_model_slug is not None and not preparation.unrestricted_population:
        raise HTTPException(status_code=403, detail="Shared definition requires unrestricted row access")
    bound = preparation.bound
    persona = preparation.persona
    field_compatibility = preparation.field_compatibility
    historical_ctx = None
    if internal_historical_read_as_of is not None:
        from shared.semantic.materialization_plan import capabilities_of
        from src.rewrite.dialects import historical_read_render_scope

        historical_ctx = await _build_historical_read_context(
            db, bound, internal_historical_read_as_of,
        )
        with historical_read_render_scope(historical_ctx):
            decision = await _owner_api_governed_query._route_prepared_query(
                preparation, body, db, principal=principal, user_identity=user_identity,
                tenant_id=tenant_id, read_only=True,
            )
        rendered_tables = getattr(bound.source_evidence, "rendered_source_tables", None)
        source_mismatch = False
        if historical_ctx.applied and rendered_tables and historical_ctx.source_types_by_id:
            for tbl in rendered_tables.values():
                sid = getattr(tbl, "data_source_id", None)
                if sid is not None:
                    conn_type = historical_ctx.source_types_by_id.get(str(sid))
                    caps = capabilities_of(conn_type) if conn_type else None
                    if caps is None or not caps.historical_read_clause:
                        source_mismatch = True
                        break
        if historical_ctx.applied and (
            historical_ctx.unpinnable
            or source_mismatch
            or decision.route_type != "source"
        ):
            historical_ctx = None
            decision = await _owner_api_governed_query._route_prepared_query(
                preparation, body, db, principal=principal, user_identity=user_identity,
                tenant_id=tenant_id, read_only=True,
            )
    else:
        decision = await _owner_api_governed_query._route_prepared_query(
            preparation, body, db, principal=principal, user_identity=user_identity,
            tenant_id=tenant_id, read_only=True,
        )
    if body.canonical_sql:
        # Stored builds must not freeze a read-time period comparison.
        from src.rewrite.period_operations import MIXED_MEMBERS_PREFIX

        if MIXED_MEMBERS_PREFIX in (decision.rewritten_query or ""):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail={"message": "A stored copy cannot hold a time-comparison measure: it "
                        "is calculated from the model's periods when the report "
                        "is read. Leave time-comparison measures out of the "
                        "stored definition.", "error_type": "feature_not_supported", "sqlstate": "0A000"},
            )

    field_surface = _field_surface_from_bound(bound) if (
        logical_query.select_star or include_bound_field_surface
    ) else None
    if include_hierarchy_surface and field_surface is not None:
        field_surface.hierarchies = await _owner_api_field_surface._bound_hierarchy_ids(
            bound, body, db, principal, persona_id, persona,
        )
    # Field-list probes need the governed plan, not its diagnostic drawer.
    # Building an unused trace resolves connection/accelerator metadata for
    # every candidate (Bug-11106). Ordinary Explain retains its full trace.
    trace = (
        await query_trace._build_trace(body, logical_query, bound, decision, db, executed=False)
        if include_trace else PipelineTrace()
    )
    materialization_source_schema = None
    if internal_build_hidden and body.canonical_sql and decision.route_type == "source":
        from src.rewrite.table_resolution import source_type_schema

        tables = bound.source_evidence.rendered_source_tables
        columns = getattr(bound.deployed_shape, "columns_by_id", None)
        if tables and columns:
            materialization_source_schema = source_type_schema(tables, columns).mapping
    pocket_compile = (
        isinstance(current_user, CurrentServiceUser)
        and current_user.service_principal == "pocket-refresh"
        and current_user.pocket_creator_context
    )
    key_checks = None
    if decision.route_type == "source" and (pocket_compile or (internal_build_hidden and body.canonical_sql)):
        from shared.semantic.build_join_keys import build_key_checks, columns_needing_rule, unread_lookup_checks
        from src.routing.cross_connection_parity import source_comparison_rules

        shape, evidence = bound.deployed_shape, bound.source_evidence
        rendered = (evidence.rendered_source_tables, evidence.join_ids)
        # The rules come from the source this build reads. Recorded ones may
        # describe a database the source no longer points to.
        columns = columns_needing_rule(shape, *rendered)
        rules = await source_comparison_rules(db, bound.model, shape, columns) if columns else None
        key_checks = build_key_checks(shape, *rendered, rules)
        if pocket_compile:
            key_checks += unread_lookup_checks(shape, *rendered)
    named_query_compile = (
        isinstance(current_user, CurrentServiceUser)
        and current_user.service_principal == "named-query-refresh"
        and decision.route_type == "source" and not body.canonical_sql
    )
    from shared.artifact_version_gate import FUNCTION_SEMANTICS_VERSION

    response = ExplainResponse(
        route_type=decision.route_type,
        aggregate_id=decision.aggregate_id,
        pocket_id=decision.pocket_id,
        reason=decision.reason,
        rewritten_query=decision.rewritten_query,
        requested_measures=[m.name for m in bound.resolved_measures],
        requested_dimensions=[d.name for d in bound.resolved_dimensions],
        grain=logical_query.grain,
        query_fingerprint=logical_query.query_fingerprint,
        security_rules_applied=_owner_api_query_contracts._security_rule_ids(decision),
        materialization_key_checks=key_checks or None,
        materialization_source_schema=materialization_source_schema,
        pocket_function_semantics_version=(
            FUNCTION_SEMANTICS_VERSION
            if pocket_compile and decision.route_type == "source" and not body.canonical_sql
            else None
        ),
        function_semantics_version=(
            FUNCTION_SEMANTICS_VERSION if named_query_compile else None
        ),
        named_query_population_contract_version=(
            NQ_POPULATION_CONTRACT_VERSION if named_query_compile else None
        ),
        historical_read_applied=(
            bool(
                historical_ctx is not None
                and historical_ctx.is_applied
                and decision.route_type == "source"
            )
            if internal_historical_read_as_of is not None
            else None
        ),
        historical_read_tables=(
            [list(parts) for parts in historical_ctx.pinned_tables]
            if (
                internal_historical_read_as_of is not None
                and historical_ctx is not None
                and historical_ctx.is_applied
                and decision.route_type == "source"
            )
            else None
        ),
        pocket_population=(
            creator_population_record(
                bound,
                None if persona is not None and persona.bypass_row_security else preparation.compiled_rls,
            )
            if pocket_compile
            else None
        ),
        pocket_output_source_columns=(
            _owner_api_field_surface.pocket_output_source_columns(bound)
            if logical_query.select_star and pocket_compile
            else None
        ),
        trace=trace,
        field_compatibility=field_compatibility,
        aggregate_skipped_reasons=list(
            getattr(decision, "aggregate_skipped_reasons", None) or []
        ),
        filter_columns_missing=list(
            getattr(decision, "filter_columns_missing", None) or []
        ),
        field_surface=field_surface,
    )
    if join_key_deployed_version_id is not None:
        if str(bound.model.deployed_version_id) != join_key_deployed_version_id:
            raise HTTPException(status_code=409, detail="Deployed model changed; reload its field surface")
        response._join_key_field = _bound_join_key_field(bound)
    if star_expanded_projection:
        response._named_query_star_projection = tuple(
            expression.inner_column for expression in bound.logical_query.select_expressions
            if expression.inner_column is not None
        )
    plan = complex_query_execution._complex_sql_plan(
        body, logical_query, bound.model, bound.logical_query.admitted_model_relations,
    )
    if plan is None:
        response._named_query_preparation = preparation
    if plan is not None:
        # Ordinary Explain owns the child's persona/RLS/route proof too. A
        # part is a leaf SELECT, so it cannot recursively decompose itself.
        child_plans = []
        for part in plan.parts:
            child = await _handle_explain(
                body.model_copy(update={"raw_query": part.sql}), db,
                principal=principal, persona_id=persona_id, persona=persona,
                current_user=current_user, include_trace=False, measure_filters=measure_filters,
                saved_item_model_slug=saved_item_model_slug,
                named_object_bearer=bearer,
            )
            child_plans.append({
                "role": "part", "conditional": True,
                "model_id": str(bound.model.id), "route_type": child.route_type,
                "aggregate_id": child.aggregate_id, "pocket_id": child.pocket_id,
                "reason": child.reason, "rewritten_query": child.rewritten_query,
                "security_rules_applied": child.security_rules_applied,
                "aggregate_skipped_reasons": child.aggregate_skipped_reasons,
                "filter_columns_missing": child.filter_columns_missing,
            })
        response.route_type = "composite"
        response.aggregate_id = None
        response.pocket_id = None
        response.reason = (
            "Possible composite from governed parts when result types and working-area "
            "capacity permit; otherwise the whole statement uses the source."
        )
        response.composition_steps = [*child_plans, {
            "role": "source_fallback", "conditional": True,
            "route_type": decision.route_type, "reason": decision.reason,
            "rewritten_query": decision.rewritten_query,
            "security_rules_applied": _owner_api_query_contracts._security_rule_ids(decision),
            "aggregate_skipped_reasons": response.aggregate_skipped_reasons,
            "filter_columns_missing": response.filter_columns_missing,
        }]
        response.aggregate_skipped_reasons = []
        response.filter_columns_missing = []
    return response


async def _build_historical_read_context(
    db: AsyncSession, bound: BoundQuery, moment: SourceMoment,
):
    """Resolve connector historical-read capability once for an internal refresh explain."""
    from shared.semantic.materialization_plan import capabilities_of
    from src.rewrite.dialect_resolution import model_source_connection_types
    from src.rewrite.dialects import HistoricalReadRenderContext

    source_types: tuple[tuple[str, str], ...] = ()
    try:
        source_types = await model_source_connection_types(db, bound.model.id)
    except Exception:  # noqa: BLE001 - minimal unit fixtures without DataSource rows
        source_types = ()

    dialect_clauses: dict[str, set[str]] = {}
    for _source_id, conn_type in source_types:
        caps = capabilities_of(conn_type)
        if caps is None:
            continue
        dialect_clauses.setdefault(caps.sqlglot_dialect, set()).add(
            caps.historical_read_clause
        )
    clause_by_dialect = {
        dialect: next(iter(clauses)) if len(clauses) == 1 else ""
        for dialect, clauses in dialect_clauses.items()
    }
    return HistoricalReadRenderContext(
        moment=moment,
        clause_by_dialect=clause_by_dialect,
        use_dialect_fallback=not source_types,
        source_types_by_id=dict(source_types),
    )


def _bound_join_key_field(bound: BoundQuery) -> _owner_api_query_contracts.JoinKeyField | None:
    projections = bound.logical_query.select_expressions
    if len(projections) != 1:
        return None
    projection = projections[0]
    if projection.alias is not None:
        return None
    node = sqlglot.parse_one(projection.raw_text, read="postgres")
    if not isinstance(node, sqlglot.exp.Column) or node.table or isinstance(node.this, sqlglot.exp.Star):
        return None

    matches = [
        (kind, field)
        for kind, fields in (("dimension", bound.resolved_dimensions), ("measure", bound.resolved_measures))
        for field in fields if field.name.casefold() == node.name.casefold()
    ]
    if len(matches) != 1:
        return None
    kind, field = matches[0]
    shape = bound.deployed_shape
    if shape is None:
        return None
    if getattr(field, "is_measure_as_dimension", False):
        # An ungrouped SQL projection reads a measure's raw value. Its
        # bound identity still points to the deployed measure used by BI.
        field = next((measure for measure in shape.measures if measure.id == field.id), None)
        if field is None:
            return None
        kind = "measure"
    column = shape.columns_by_id.get(str(field.source_column_id))
    if column is None or column.get("hidden_reason") != "join":
        return None
    return _owner_api_query_contracts.JoinKeyField(
        name=field.name, kind=kind, data_type=column.get("data_type"),
        id=str(field.id) if kind == "dimension" else None,
        display_name=getattr(field, "display_name", None),
        is_time_dim=True if kind == "dimension" and getattr(field, "is_time_dim", False) else None,
        default_agg=getattr(field, "default_agg", None),
        format=getattr(field, "format", None),
        semi_additive_behavior=getattr(field, "semi_additive_behavior", None),
    )
