"""Orchestrate governed preparation, execution and response construction."""
from __future__ import annotations

import asyncio
import dataclasses
import time
import uuid
from typing import Any, Optional

from fastapi import HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

import shared.config.settings as _owner_config_settings
import src.api.cached_result_origin as cached_result_origin
import src.api.complex_query_execution as complex_query_execution
import src.api.composed_query as composed_query
import src.api.composite_execution as api_composite_execution
import src.api.field_compatibility as _owner_api_field_compatibility
import src.api.governed_query as _owner_api_governed_query
import src.api.kpi_table_query as api_kpi_table_query
import src.api.named_query_execution as api_named_query_execution
import src.api.query_admission as query_admission
import src.api.query_cache as api_query_cache
import src.api.query_contracts as _owner_api_query_contracts
import src.api.query_failure_log as _owner_api_query_failure_log
import src.api.query_observation as query_observation
import src.api.query_parameters as _owner_api_query_parameters
import src.api.query_result_freshness as query_result_freshness
import src.api.query_success_log as query_success_log
import src.api.query_trace as query_trace
import src.api.result_column_roles as result_column_roles
import src.execution.dispatcher as _owner_execution_dispatcher
import src.ir.logical_query as _owner_ir_logical_query
import src.params.named_list_resolver as _owner_params_named_list_resolver
import src.security.persona_gate as _owner_security_persona_gate
import src.semantic.snapshot_resolver as semantic_snapshot_resolver
from shared.auth.middleware import CurrentUser
from shared.cache.result_cache import ResultCache
from shared.db.models import DataSource, Model
from shared.saved_result_legality import FreshnessMode
from shared.source_updates import SOURCE_UPDATE_REASON
from src.api.composite_execution import _body_requested_freshness, _execute_selected_scalar_program
from src.api.discover_members import _execute_caption_columns
from src.api.error_detail import client_bind_error_detail
from src.api.field_surface import _ai_bound_field_ids, _ai_bound_source_columns
from src.api.query_contracts import ExecuteRequest, ExecuteResponse
from src.api.result_column_roles import execute_column_roles_and_period_types
from src.ir.logical_query import LogicalQuery, SemanticBindingError, UnsupportedSQL
from src.parsing.sql_parser import GroupByError, SyntaxErrorInSQL
from src.rewrite.dialects import CANONICAL, dialect_capability
from src.routing.named_query_resolver import (
    NamedQueryReference,
    named_query_reference,
    sql_references_named_query_position,
)
from src.security import Principal
from src.semantic.output_measures import bound_output_measures, measures_for_result


def check_expected_deployment(model: Model | None, expected: str | None) -> None:
    if expected is not None and (model is None or str(model.deployed_version_id) != expected):
        raise HTTPException(status_code=409, detail="Deployed model changed; reload its field surface")


def _apply_row_limit(query: Any, row_limit: int | None) -> int | None:
    """Fetch one extra row only when the server cap binds."""
    if api_composite_execution._selected_server_row_cap(query, row_limit) is not None:
        query.limit = row_limit + 1
        return row_limit
    return None


async def _handle_execute(
    body: ExecuteRequest,
    db: AsyncSession,
    user_identity: str,
    principal: Principal | None = None,
    current_user: CurrentUser | None = None,
    service_scope_verified: bool = False,
    persona_id: Optional[str] = None,
    persona: Any | None = None,
    tenant_id: str = "",
    drill_join_path_ids: Optional[list[str]] = None,
    drill_detail_rows: bool = False,
    named_query_id: uuid.UUID | None = None,
    named_query_fallback_reason: str | None = None,
    star_expanded_projection: bool = False,
    named_query_aliases: dict[str, str] | None = None,
    admitted_query: LogicalQuery | None = None,
) -> ExecuteResponse:
    if body.expected_deployed_version_id is not None:
        model = await db.get(Model, body.model_id)
        check_expected_deployment(model, body.expected_deployed_version_id)
    if persona is None and persona_id:
        persona = await _owner_security_persona_gate.load_persona(
            db, model_id=body.model_id, persona_id=persona_id,
        )
    if current_user is not None:
        # Whether this caller may use deployed draft named lists, unless the
        # persona resolution of this request already recorded its caller.
        _owner_params_named_list_resolver.record_named_list_caller(
            body.model_id, current_user, keep_existing=True,
        )

    # 0. Bind model parameters into the SQL before parse (F-029-01).
    await _owner_api_query_parameters._bind_query_parameters(
        body, db, persona_id,
        persona=persona, principal=principal,
        bearer=getattr(current_user, "raw_token", "") or "",
        user_identity=user_identity, tenant_id=tenant_id,
    )

    # 1. Parse to IR
    try:
        logical_query = (
            _owner_api_query_parameters._parse(body, admitted_query=admitted_query)
            if admitted_query is not None else _owner_api_query_parameters._parse(body)
        )
    except UnsupportedSQL as e:
        # F-003-03 / F-003-04: the DAX normalizer rejects unrepresentable
        # SUMMARIZE(COLUMNS) arguments and raw MDX with a typed error rather
        # than silently dropping grain/filters or routing non-SQL to source.
        # Surface it as a clean 422 feature_not_supported, not a generic 400.
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"message": str(e), "error_type": "feature_not_supported", "sqlstate": e.sqlstate},
        )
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
        # Bug-6553: unexpected ValueError stays generic — no raw leak.
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=_owner_api_field_compatibility._client_parse_error_detail(e),
        )
    except Exception:
        # Bug-6553: non-parse exceptions are server faults — 500 without
        # exception detail to prevent information leakage.
        _owner_api_query_failure_log.logger.exception("Unexpected error during query parse")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Internal server error during query parse",
        )
    if drill_join_path_ids:
        logical_query.drill_join_path_ids = [
            str(join_id) for join_id in drill_join_path_ids if join_id
        ]
    logical_query.drill_detail_rows = drill_detail_rows
    # Bug-9899: the caller (never parsed SQL) says this explicit projection was
    # expanded from a ``SELECT *`` over the model, so the persona allow-list
    # gate and the column-level-security gate narrow it instead of denying it.
    if star_expanded_projection:
        logical_query.star_expanded = True
    logical_query.resolved_parameters = dict(body.resolved_parameters)

    from src.api.shared_member_execute import execute_shared_members

    shared_members = await execute_shared_members(
        body, logical_query, db, user_identity=user_identity, principal=principal,
        current_user=current_user, service_scope_verified=service_scope_verified,
        persona_id=persona_id, persona=persona, tenant_id=tenant_id,
    ) if not drill_detail_rows and not drill_join_path_ids and not named_query_id else None
    if shared_members is not None:
        return shared_members

    if await composed_query._is_independent_totals_request(body, logical_query, db, persona):
        return await composed_query._execute_independent_totals(
            body, logical_query, db, user_identity=user_identity,
            principal=principal, current_user=current_user,
            service_scope_verified=service_scope_verified, persona_id=persona_id,
            persona=persona, tenant_id=tenant_id,
        )

    if (
        getattr(logical_query, "has_complex_sql", False)
        and named_query_id is None
        and not drill_join_path_ids
        and not drill_detail_rows
        and not star_expanded_projection
    ):
        answered = await complex_query_execution._execute_complex_in_parts(
            body, logical_query, db, user_identity=user_identity,
            principal=principal, current_user=current_user,
            service_scope_verified=service_scope_verified, persona_id=persona_id,
            persona=persona, tenant_id=tenant_id,
        )
        if answered is not None:
            return answered

    from src.composition.refusals import as_measures_not_available

    try:
        selected_semantic_program_id, prepared_program = await composed_query._prepare_composed_request(
            body, logical_query, db,
            principal=principal, current_user=current_user,
            service_scope_verified=service_scope_verified,
            user_identity=user_identity, tenant_id=tenant_id, persona=persona,
        )
    except HTTPException as exc:
        raise await as_measures_not_available(
            exc, body, logical_query, db, persona=persona, current_user=current_user) from exc
    if prepared_program is not None:
        composition_started = time.monotonic()
        selected_output = getattr(
            getattr(prepared_program, "selected", None),
            "semantic_program",
            None,
        )
        selected_output = (
            selected_output.get("output")
            if isinstance(selected_output, dict)
            else None
        )
        if (
            isinstance(selected_output, dict)
            and selected_output.get("shape") == "row_aligned"
        ):
            execute_selected = api_composite_execution._execute_selected_row_aligned_program(
                prepared_program,
                logical_query=logical_query,
                db=db,
                user_identity=user_identity,
                tenant_id=tenant_id,
                client_kind=body.client_kind,
                request_started=composition_started,
                semantic_program_id=selected_semantic_program_id,
                row_limit=body.row_limit,
                force_route=body.force_route,
                requested_freshness=_body_requested_freshness(body),
                home_persona=persona,
            )
        else:
            execute_selected = _execute_selected_scalar_program(
                prepared_program,
                logical_query=logical_query,
                db=db,
                user_identity=user_identity,
                tenant_id=tenant_id,
                client_kind=body.client_kind,
                request_started=composition_started,
                semantic_program_id=selected_semantic_program_id,
                row_limit=body.row_limit,
                force_route=body.force_route,
                requested_freshness=_body_requested_freshness(body),
                home_persona=persona,
            )
        # The source executor bounds each child statement, but a selected
        # program can contain several children plus staging, combination, and
        # receipt publication.  Bound that whole admitted operation with the
        # same configured completion margin used by workarea purge deadlines.
        try:
            async with asyncio.timeout(
                _owner_config_settings.get_settings().RUNTIME_WORKAREA_ADMITTED_REQUEST_COMPLETION_MARGIN_SECONDS
            ):
                return await execute_selected
        except TimeoutError as exc:
            raise HTTPException(
                status_code=status.HTTP_408_REQUEST_TIMEOUT,
                detail={
                    "message": "The selected composite answer exceeded the request timeout.",
                    "error_type": "timeout",
                },
            ) from exc

    # 1.2 Row-limit clamp (F-027-02): the smaller of the query's own
    # LIMIT and the caller's row_limit wins. Applied before the cache
    # key is computed so limited and unlimited shapes never collide.
    #
    # Bug-7998 / F-027-02 [CRITICAL]: when the caller's ``row_limit`` is the
    # binding cap, fetch cap+1 rows so we can tell the caller (the MCP server
    # renders this) that MORE rows matched than were returned — a capped
    # extract must never be presented as complete. The probe row is trimmed
    # off the response below. ``_server_row_cap`` is the effective cap (None
    # when no row_limit applied). The query's OWN LIMIT is the caller's explicit
    # intent, not a server cap, so it does not trigger the truncation marker.
    _server_row_cap = _apply_row_limit(logical_query, body.row_limit)

    # 1.5 Intercept $KPIs virtual table queries
    kpi_table_hit = api_kpi_table_query._detect_kpi_table(logical_query)
    if kpi_table_hit:
        # Validate the deployed declarations. The model-service evaluator
        # binds each KPI and its dependencies to their governed fact groups.
        try:
            if body.fact_group_id is None and not body.model_fact_groups:
                await semantic_snapshot_resolver.ensure_deployed_query_execution_supported(
                    body.model_id, db, logical_query=logical_query, allow_unselected=True,
                )
        except _owner_ir_logical_query.DeployedSnapshotUnavailableError as exc:
            raise _owner_api_query_contracts.DeployedSnapshotConflict(str(exc)) from exc
        except SemanticBindingError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=client_bind_error_detail(exc),
            ) from exc
        return await api_kpi_table_query._handle_kpi_table_query(
            db,
            body.model_id,
            logical_query,
            persona=persona,
            principal=principal,
            user_identity=user_identity,
            tenant_id=tenant_id,
            client_kind=body.client_kind,
            server_row_cap=_server_row_cap,
            bearer=getattr(current_user, "raw_token", "") if current_user else "",
            **({"query_scope": body} if body.fact_group_id is not None or body.model_fact_groups or body.model_personas or body.session_vars else {}),
        )

    # 1.6 Intercept Named Query references (`SELECT * FROM @name`).
    # Recognition is a pre-parse STRUCTURAL check on the raw SQL (token-level,
    # mirroring the Named List lexer-span technique — not how sqlglot parses
    # ``@x`` in FROM position). The accepted v1 shape is the whole-statement
    # reference, optionally with a trailing LIMIT/OFFSET and a quoted name
    # (Bug-9398); a decorated shape (projection subset, join, WHERE against it,
    # ORDER BY, nested) dispatches here too so the resolver can raise the
    # specific NQ_UNSUPPORTED_SHAPE 400 instead of a generic parse/bind failure.
    # Lane 6 (owner decision D2, step 2): a persisted Named Query result answers an
    # ordinary query that IS its definition (exact normalised statement, literals
    # kept), through the same Named Query path below — security, freshness and live
    # fallback included. A pinned route keeps its own contract, and a Named
    # Query sent back through Execute for live service is already classified.
    _nq_matched_name = None
    # A definition is canonical SQL, so only a statement written in that same
    # dialect can be the same question as its text.
    if (not drill_detail_rows and "@" not in body.raw_query and body.force_route is None
            and named_query_fallback_reason is None
            and body.fact_group_id is None and not body.model_fact_groups
            and dialect_capability(_owner_api_query_parameters._input_dialect(body), CANONICAL)):
        from src.routing.named_query_resolver import matching_named_query

        try:
            _nq_matched_name = await matching_named_query(
                body.model_id, db, body.raw_query, request=body, parsed_query=logical_query,
                principal=principal, persona=persona, persona_id=persona_id, current_user=current_user,
                user_identity=user_identity, tenant_id=tenant_id,
            )
        except Exception:  # noqa: BLE001 — optional fast path; the ordinary path reports errors
            _owner_api_query_failure_log.logger.debug("named query match skipped for model %s", body.model_id, exc_info=True)
            _nq_matched_name = None
    if _nq_matched_name is not None or "@" in body.raw_query:
        # The outer statement is read in the dialect its producer wrote it in;
        # a selected definition is compiled in its own canonical dialect.
        _nq_input_dialect = _owner_api_query_parameters._input_dialect(body)
        _nq_reference = (
            NamedQueryReference(_nq_matched_name) if _nq_matched_name is not None
            else named_query_reference(
                body.raw_query, _nq_input_dialect, relation_aliases=named_query_aliases,
            )
        )
        _nq_ref_name = (
            _nq_reference.name if _nq_reference is not None
            else sql_references_named_query_position(
                body.raw_query, _nq_input_dialect, relation_aliases=named_query_aliases,
            )
        )
        if _nq_ref_name is not None:
            nq_response = await api_named_query_execution._handle_named_query_reference(
                db,
                body,
                logical_query,
                reference=_nq_reference,
                ref_name=_nq_ref_name,
                persona=persona,
                principal=principal,
                bearer=getattr(current_user, "raw_token", "") or "",
                user_identity=user_identity,
                tenant_id=tenant_id,
                client_kind=body.client_kind,
                server_row_cap=_server_row_cap,
                force_route=body.force_route,
                row_limit=body.row_limit,
                implicit_match=_nq_matched_name is not None,
                named_query_aliases=named_query_aliases,
            )
            if nq_response is not None:
                return nq_response

    # 1.7 Bug-10282: a statement that names no model relation binds to nothing
    # and would otherwise reach the model's source connection verbatim
    # (``SELECT current_user``), outside governance. The JDBC gateway answers
    # FROM-less probes itself and never forwards them here.
    query_admission._reject_modelless_statement(logical_query)

    try:
        preparation = await _owner_api_governed_query._prepare_governed_query(
            logical_query,
            body,
            db,
            principal=principal,
            persona_id=persona_id,
            persona=persona,
            user_identity=user_identity,
            tenant_id=tenant_id,
            current_user=current_user,
            named_query_id=named_query_id,
            named_query_fallback_reason=named_query_fallback_reason,
        )
    except HTTPException as exc:
        raise await as_measures_not_available(
            exc, body, logical_query, db, persona=persona, current_user=current_user) from exc
    return await _execute_prepared(
        body, db, user_identity, preparation, logical_query, _server_row_cap,
        principal=principal, current_user=current_user, service_scope_verified=service_scope_verified,
        persona_id=persona_id, tenant_id=tenant_id, named_query_id=named_query_id,
        named_query_fallback_reason=named_query_fallback_reason,
    )


async def _execute_prepared(
    body: ExecuteRequest, db: AsyncSession, user_identity: str,
    preparation: Any, logical_query: LogicalQuery, _server_row_cap: int | None,
    *, principal: Principal | None, current_user: CurrentUser | None,
    service_scope_verified: bool, persona_id: str | None, tenant_id: str,
    named_query_id: uuid.UUID | None = None, named_query_fallback_reason: str | None = None,
    prepared_route: Any | None = None,
) -> ExecuteResponse:
    """Shared execution after admission, including the cache and truncation probe."""
    bound = preparation.bound
    persona = preparation.persona
    field_compatibility = preparation.field_compatibility
    _compiled_rls = preparation.compiled_rls
    _rls_policy_hash = preparation.rls_policy_hash

    # Shared preparation already enforced persona policy and field compatibility.

    # 2.6 Cache lookup — keyed by model, tenant, principal, query shape,
    # include_hidden, force_route, deployed version, and RLS policy hash.
    # Persona-scoped queries bypass cache entirely because persona policy
    # is mutable and can change within TTL.
    # Bug-7762: queries governed by user_mapping RLS rules also bypass the
    # cache. Mapping-table rows live on the source database and can be
    # mutated out-of-band (no API hook, no eviction signal). The
    # policy_hash captures only rule IDs + compiled SQL template, NOT the
    # mapping-table contents, so a revoked mapping row would still hit a
    # stale cached result — a data leak. Bypassing is the fail-closed
    # choice, matching the persona pattern.
    _has_user_mapping_rls = (
        _compiled_rls is not None
        and bool(getattr(_compiled_rls, "mapping_source_ids", ()))
    )
    # Lane 7: the cache answers CURRENT requests only. A MAX_AGE or AS_OF
    # request is always judged by the router's freshness rule, never served a
    # cached answer produced under a different request.
    _cache_current_only = (
        getattr(getattr(bound, "requested_freshness", None), "mode", None)
        in (None, FreshnessMode.CURRENT)
    )
    from src.api.query_cache import has_volatile_request

    cache_dialect = logical_query.input_dialect or "postgres"
    cache_tree = _owner_ir_logical_query.raw_query_statement(logical_query)
    _request_volatile = has_volatile_request(
        cache_tree, bound, sql=logical_query.raw_query, dialect=cache_dialect,
        check_routines=False,
    )
    # Without a serializable bound shape, a cache key cannot preserve the
    # governed projections. Continue through the ordinary query route.
    _cache_eligible = (
        _cache_current_only and persona is None and not persona_id and not _has_user_mapping_rls
        and not body.model_personas
        and named_query_fallback_reason != SOURCE_UPDATE_REASON
        and not _owner_execution_dispatcher.member_lookahead_active()
        and dataclasses.is_dataclass(bound.logical_query)
    )
    if _cache_eligible and not _request_volatile:
        # Semantic fields and rewritten measure aggregates can introduce a
        # source clock or non-repeatable routine absent from the request text.
        _request_volatile = await api_query_cache.has_volatile_semantics(
            bound, db,
            request_tree=cache_tree,
            request_sql=logical_query.raw_query,
            request_dialect=cache_dialect,
            force_route=body.force_route,
            security=_compiled_rls,
            persona=persona,
        )
    cached = cache_key = None
    if _cache_eligible and not _request_volatile:
        # F-007-10 (closed in passing with H2): the hash must capture the
        # FULL row-security matching subject, not just the identity. Roles,
        # groups and claims all drive which RLS rules fire — two callers
        # sharing an identity but differing in any of them (re-login with
        # new roles/claims, admin simulate-as) must never collide on a
        # cached result within the TTL.
        principal_hash = ResultCache.make_principal_hash({
            "user_identity": user_identity,
            "roles": sorted(principal.roles) if principal else [],
            "groups": sorted(principal.groups) if principal else [],
            "claims": principal.claims if principal else {},
            "unmatched_role_coverage_exempt": (
                principal.unmatched_role_coverage_exempt if principal else False
            ),
        })
        # Grouping sets and caption projections are applied during governed
        # preparation and only the bound query carries the final shape.
        _q_dict = dataclasses.asdict(bound.logical_query)
        if body.fact_group_id is not None or body.model_fact_groups:
            _q_dict["requested_fact_group_id"] = body.fact_group_id
            _q_dict["model_fact_groups"] = body.model_fact_groups
        if _owner_execution_dispatcher.member_timestamp_identity_active():
            _q_dict["member_timestamp_identity"] = True
            _q_dict["caption_dimensions"] = body.caption_dimensions
        query_hash = ResultCache.make_query_hash(_q_dict)
        # B15 / F-013-01: the deployed version id is part of the cache key so a
        # Deploy invalidates cached results immediately. Without it, a query
        # cached under the previous deployment would be served stale after a
        # deploy — the served shape changed but the cached numbers did not,
        # defeating the snapshot pin.
        deployed_ver = str(getattr(bound.model, "deployed_version_id", "") or "")
        # Bug-8250 re-gate (finding 5): the deployed VERSION ID alone does not
        # identify the deployed definition. A revert to the currently-deployed
        # version, and a redeploy of the same version after draft edits, both
        # leave ``deployed_version_id`` unchanged and bump ``deploy_epoch``
        # (Bug-7140) — so a result cached before the move still matched its key
        # and was replayed with the OLD numbers. This fast path returns before
        # ``route_query``, so NEITHER the aggregate nor the pocket built-for gate
        # ever runs on a cache hit; the key is the only thing standing between a
        # superseded result and the client. Eviction cannot cover it either:
        # ``DELETE /cache/models/{id}`` only clears the replica that receives it,
        # while key discrimination misses on every replica at once (the
        # cross-replica mechanism documented in shared/cache/result_cache.py).
        # ``Model.deploy_epoch``'s own docstring already specified this key.
        deploy_epoch = str(getattr(bound.model, "deploy_epoch", "") or "")
        # Bug-7038: include the RLS policy hash so that tightening a rule
        # (editing, creating, or deleting) causes a cache miss on all
        # replicas — the new compiled predicate produces a different hash,
        # and the old cached entry's key no longer matches. When no RLS
        # rules apply the hash is "" (empty string), preserving the pre-fix
        # key space for non-RLS queries.
        # Bug-7998 / F-027-02 (Fable review): include the caller's row_limit
        # in the cache key so a probe-clamped request (limit = cap+1) and an
        # intent-limited request (same logical limit, no cap) cannot alias.
        # Without this, the first-cached variant's truncated/row_limit flags
        # would be replayed verbatim to a different caller, hiding or
        # fabricating truncation.
        # Bug-8250: the key is assembled by ``ResultCache.make_cache_key``, in the
        # same module as the invalidation contract it has to satisfy. Building it
        # inline here is how ``deploy_epoch`` came to be missing while the
        # contract said it was present.
        cache_key = ResultCache.make_cache_key(
            model_id=body.model_id,
            tenant_id=tenant_id,
            principal_hash=principal_hash,
            persona_id=persona.id if persona else None,
            query_hash=query_hash,
            force_route=body.force_route,
            include_hidden=body.include_hidden,
            deployed_version_id=deployed_ver,
            rls_policy_hash=_rls_policy_hash,
            row_limit=body.row_limit,
            deploy_epoch=deploy_epoch,
            security_epoch=getattr(bound.model, "security_epoch", 0),
            # Bug-13052: refresh owners commit this durable epoch with the new
            # data. A newer freshness stamp cannot make cached older rows new.
            data_epoch=getattr(bound.model, "data_epoch", 0),
        )
        cached = api_query_cache._cache.get(cache_key)
        if cached is not None and len(cached.rows) > await _owner_execution_dispatcher.model_result_max_rows(
            db, bound.model.id,
        ):
            # A lowered result cap or a legacy entry may make this answer
            # ineligible. Let routed execution enforce the current limit.
            api_query_cache._cache.delete(cache_key)
            cached = None

    cache_origin_evidence = None
    served_cached = None
    if cached is not None:
        if cached is not None:
            served_cached = await query_result_freshness._cached_response_with_current_freshness(
                cached,
                db,
                model_id=bound.model.id,
            )
            # Bug-8581: the artifact the cached response names is gone or no
            # longer servable (a deleted/retired pocket or aggregate). Drop the
            # entry and fall through to a real route so the query is answered
            # from whatever CAN serve it now, instead of replaying route metadata
            # for an artifact that no longer exists and a routed_sql that may
            # name a dropped table. No cache-hit log is written: nothing was
            # served from cache.
            if served_cached is None:
                api_query_cache._cache.delete(cache_key)
                cached = None
            else:
                cache_origin_evidence = cached_result_origin._cache_origin_evidence(served_cached)
                if cache_origin_evidence is None:
                    # The cache entry does not record what served it. Fall
                    # through to the normal route.
                    api_query_cache._cache.delete(cache_key)
                    cached = None
        if cached is not None:
            # F-030-03: a cache hit must still write the QueryLog row, emit the
            # Prometheus counters, the query-audit log line, and the platform
            # audit record — otherwise hot (cacheable) queries are an
            # observability blind spot: undercounted volume / top-users and no
            # "who saw this data" audit evidence. Recorded as the cached
            # route_type with execution_ms=0 (served-from-cache), no miss row.
            cache_receipt_id = await query_success_log.record_query_cache_hit(
                db,
                bound=bound,
                compiled_rls=_compiled_rls,
                cached=served_cached,
                user_identity=user_identity,
                tenant_id=tenant_id,
                persona=persona,
                client_kind=body.client_kind,
                origin_evidence=cache_origin_evidence,
                named_query_id=named_query_id,
                named_query_fallback_reason=named_query_fallback_reason,
            )
            # A receipt is per acknowledgement, not part of the shared cache
            # value.  Attach the newly-created ID only to this caller's copy;
            # the next cache hit must create and return its own receipt.
            # A failed best-effort write has no current acknowledgement; the
            # cached origin remains provenance, never a substitute receipt ID.
            response = served_cached.model_copy(update={"receipt_id": cache_receipt_id})
            if body.client_kind == "headless":
                response._result_security_scope = _owner_api_query_contracts._result_security_scope(
                    model=bound.model, persona=persona, compiled=_compiled_rls,
                    fact_group_id=logical_query.composed_fact_group_id,
                )
            if body.client_kind == "maintenance":
                # The hit was admitted under the binding and policy hash
                # prepared for this request. Keep its probe evidence even
                # when the original request was not a simulation.
                response._row_security_binding = _owner_api_query_contracts.row_security_binding(_compiled_rls)
            return response

    # 3. Route through the same governed preparation output used by child
    # composition. This keeps persona, compatibility, RLS, and rewrite
    # evaluation single-pass for ordinary execution.
    decision = prepared_route or await _owner_api_governed_query._route_prepared_query(
        preparation,
        body,
        db,
        principal=principal,
        user_identity=user_identity,
        tenant_id=tenant_id,
        named_query_id=named_query_id,
        named_query_fallback_reason=named_query_fallback_reason,
    )

    # Bug-11028: a time comparison whose report cells an aggregate or pocket
    # can serve is answered from governed parts; ``None`` serves today's
    # statement from the source.
    if prepared_route is None and named_query_id is None:
        from src.api.period_parts_execution import answer_time_comparison_in_parts

        composed = await answer_time_comparison_in_parts(
            body, preparation, decision, db, principal=principal,
            current_user=current_user, service_scope_verified=service_scope_verified,
            persona_id=persona_id, user_identity=user_identity, tenant_id=tenant_id,
        )
        if composed is not None:
            return composed

    try:
        rows, bytes_processed, columns, chosen_source, elapsed_ms, decision = (
            await query_observation.execute_with_observation(
                bound=bound,
                decision=decision,
                db=db,
                user_identity=user_identity,
                tenant_id=tenant_id,
                persona=persona,
                client_kind=body.client_kind,
                named_query_id=named_query_id,
                named_query_fallback_reason=named_query_fallback_reason,
            )
        )
    except HTTPException as _exec_exc:
        _exec_exc._tessallite_failure_logged = True  # type: ignore[attr-defined]
        raise

    # Bug-7998 / F-027-02: if we over-fetched by one to probe for server-cap
    # truncation, trim the probe row and report ``truncated`` so the caller
    # (MCP) never renders a capped extract as complete. The +1 probe row was
    # already counted by the observed pipeline's telemetry; that single-row
    # over-count on truncated queries is intentional and negligible.
    _truncated = False
    if _server_row_cap is not None:
        _truncated = len(rows) > _server_row_cap
        if _truncated:
            rows = rows[:_server_row_cap]

    trace = await query_trace._build_trace(
        body, logical_query, bound, decision, db,
        executed=True, chosen_source=chosen_source,
    )
    freshness = await query_result_freshness._result_freshness(
        decision,
        db,
        model_id=bound.model.id,
    )
    column_roles, period_types = execute_column_roles_and_period_types(bound, columns)
    dimension_types = await result_column_roles._execute_dimension_types(bound, columns, db)
    caption_columns = _execute_caption_columns(bound, columns, rows, body.caption_dimensions)
    response = ExecuteResponse(
        rows=rows,
        columns=columns,
        **_owner_api_query_contracts._deployment_identity(bound.model),
        executed_fact_group_id=getattr(bound.logical_query, "composed_fact_group_id", None),
        executed_source_id=(str(chosen_source.id)
                            if decision.route_type == "source" and isinstance(chosen_source, DataSource)
                            else None),
        bound_field_ids=_ai_bound_field_ids(bound),
        bound_source_columns=_ai_bound_source_columns(bound),
        truncated=_truncated,
        row_limit=_server_row_cap,
        comparison_unavailable=bool(getattr(decision, "comparison_unavailable", False)),
        route_type=decision.route_type,
        reason=decision.reason,
        aggregate_id=decision.aggregate_id,
        pocket_id=decision.pocket_id,
        execution_ms=elapsed_ms,
        bytes_processed=bytes_processed,
        rows_returned=len(rows),
        routed_sql=decision.rewritten_query,
        security_rules_applied=_owner_api_query_contracts._security_rule_ids(decision),
        persona_defaults_applied=preparation.persona_defaults_applied,
        freshness=freshness,
        trace=trace,
        field_compatibility=field_compatibility,
        receipt_id=decision.receipt_id,
        receipt_origin=cached_result_origin._build_receipt_origin_evidence(
            receipt_id=decision.receipt_id,
            route_type=decision.route_type,
            aggregate_id=decision.aggregate_id,
            pocket_id=decision.pocket_id,
            chosen_source=chosen_source,
            freshness=freshness,
            step_id=decision.step_id,
            admitted_generation=getattr(decision, "admitted_generation", None),
            executed_source_kind=getattr(decision, "executed_source_kind", None),
        ),
        caption_columns=caption_columns,
        column_types=dimension_types | period_types,
        output_measures=measures_for_result(bound_output_measures(bound), columns),
        column_roles=column_roles,
    )
    response._aggregate_skipped_reasons = list(getattr(decision, "aggregate_skipped_reasons", None) or [])
    if body.client_kind == "headless":
        response._result_security_scope = _owner_api_query_contracts._result_security_scope(
            model=bound.model, persona=persona, compiled=decision.security_compiled,
            fact_group_id=logical_query.composed_fact_group_id,
        )
    if body.client_kind == "maintenance":
        response._row_security_binding = _owner_api_query_contracts.row_security_binding(
            decision.security_compiled,
        )
    if cache_key is not None:
        # A cache value is reusable only when it records the source (and, for
        # a materialisation, the generation) that served it. A missing receipt
        # does not matter: receipts are a best-effort log.
        if cached_result_origin._cache_origin_is_complete(response) and (freshness is None or freshness.source_invalidated_at is None):
            api_query_cache._cache.set(cache_key, response)
    return response
