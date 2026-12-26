"""Rebind optimiser demand through the ordinary persona namespace owner."""
from __future__ import annotations

from dataclasses import dataclass, replace
from hashlib import sha256
import json
from collections.abc import Awaitable
from typing import Any, TypeVar

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlglot import errors, exp, parse_one

from shared.auth.middleware import (
    CurrentServiceUser, CurrentUser, has_privileged_platform_role,
    enforce_kpi_model_scope, require_capability_or_service_scopes, require_service_scope,
)
from shared.auth.project_access import ensure_project_model_access, load_authorized_model
from shared.config.settings import get_settings
from shared.auth.service_principal import (
    SCOPE_KPI_QUERY_EXECUTE, SCOPE_POCKET_REFRESH, SCOPE_WORKLOAD_BIND,
)
from shared.db.model_lock import acquire_model_definition_lock
from shared.db.models import Model, RowSecurityRule
from shared.db.session import get_tenant_db
from shared.model_snapshot.serialiser import snapshot_governance
from shared.security.predicate_compiler import RowSecurityCompileError
from shared.semantic.named_set_deadline import (
    NAMED_SET_DEADLINE_HEADER, binding_deadline, deadline_timeout, received_deadline,
)
from shared.workload_binding import (
    WILDCARD_PERSONA_DENIED_IDENTITY,
    WorkloadBindRequest, WorkloadBindResponse,
    workload_governance_digest,
)
from src.ir.logical_query import SemanticBindingError
from src.security.persona_gate import _PERSONA_DENY_ERROR_CODE, load_persona, resolve_execution_persona
from src.semantic.snapshot_resolver import (
    workload_binding_snapshot,
)

router = APIRouter()


def _is_rename_probe(query: Any) -> bool:
    return bool(getattr(query, "rename_references", ()) or getattr(query, "check_wildcard_projection", False))


class WorkloadRebindRefusal(Exception):
    """A stable, non-sensitive refusal while replaying one recorded query."""

    def __init__(
        self,
        code: str,
        *,
        status_code: int | None = None,
        original_exception: HTTPException | None = None,
    ) -> None:
        self.code = code
        self.status_code = status_code
        self.original_exception = original_exception
        super().__init__(code)


@dataclass(frozen=True)
class ReboundWorkload:
    bound: Any


async def rebind_recorded_workload(
    db: AsyncSession, model: Model, model_id: Any, query: Any,
    *, public_surface: bool = False,
) -> ReboundWorkload:
    """Revalidate and bind one stored workload through the ordinary owners."""
    from src.api import governed_query
    from src.api.query_contracts import ExecuteRequest
    from src.api.query_parameters import _parse
    from src.api.governed_query import _validate_cross_source_user_mapping_compatibility

    if query.principal is None or query.caller is None:
        raise WorkloadRebindRefusal("missing_workload_evidence")
    try:
        caller = await query.caller.resolve_user(db=db)
    except HTTPException as exc:
        raise WorkloadRebindRefusal(
            "caller_authority_unavailable" if exc.status_code >= 500
            else "caller_authority_changed",
            status_code=exc.status_code,
            original_exception=exc,
        ) from exc
    except ValueError as exc:
        raise WorkloadRebindRefusal("caller_authority_changed") from exc
    service_scope_verified = isinstance(caller, CurrentServiceUser)
    try:
        await require_capability_or_service_scopes(
            "query", (SCOPE_KPI_QUERY_EXECUTE, SCOPE_POCKET_REFRESH),
        )(caller)
        enforce_kpi_model_scope(caller, model_id)
        await ensure_project_model_access(
            db, caller, project_id=model.project_id, model_id=model.id,
            service_scope_verified=service_scope_verified,
        )
    except HTTPException as exc:
        raise WorkloadRebindRefusal(
            "caller_not_authorized", status_code=exc.status_code,
            original_exception=exc,
        ) from exc

    try:
        if public_surface:
            # A public definition has no single caller. The internal validation
            # checks each explicit surface; no query is executed under this grant.
            persona = await load_persona(
                db, model_id=str(model_id), persona_id=str(query.persona_id),
            ) if query.persona_id else None
        else:
            persona = await resolve_execution_persona(
                db, current_user=caller, model_id=str(model_id),
                requested_persona_id=str(query.persona_id) if query.persona_id else None,
            )
    except HTTPException as exc:
        raise WorkloadRebindRefusal(
            "persona_denied", status_code=exc.status_code,
            original_exception=exc,
        ) from exc
    if _is_rename_probe(query) and getattr(persona, "id", None) != query.persona_id:
        # The publication captured the effective scope. A transient grant
        # cannot substitute a different default persona during either bind.
        raise WorkloadRebindRefusal("persona_changed")
    try:
        request = ExecuteRequest(
            model_id=str(model_id), raw_query=query.query, protocol=query.protocol,
            dialect=query.dialect, fact_group_id=query.fact_group_id,
            relation_aliases=query.relation_aliases,
        )
        logical = _parse(request)
        logical.requested_fact_group_hint = request.requested_group_for(request.model_id)
    except HTTPException as exc:
        code = (
            "default_filter_invalid"
            if getattr(exc, "error_code", None) == "PERSONA_DEFAULT_FILTER_INVALID"
            else "persona_denied"
        )
        raise WorkloadRebindRefusal(
            code, status_code=exc.status_code, original_exception=exc,
        ) from exc
    except (SemanticBindingError, ValueError) as exc:
        raise WorkloadRebindRefusal("query_rebind_refused") from exc

    async def after_bind(bound, _persona):
        # Preserve the recorded caller, not the reconstructed current user.
        bound.workload_caller = query.caller

    principal = None if public_surface else query.principal
    if principal is not None and has_privileged_platform_role(caller):
        # Older records stored the policy subject separately and took the
        # coverage exemption from its role names. Use the revalidated grant.
        principal = replace(principal, unmatched_role_coverage_exempt=True)

    try:
        prepared = await governed_query._prepare_governed_stages(
            logical, db, model_id=str(model_id), principal=principal,
            persona=persona, requested_fact_group_id=query.fact_group_id,
            after_bind=after_bind,
        )
    except governed_query.GovernedPreparationError as failure:
        exc = failure.cause
        if failure.stage == "fact_group":
            if isinstance(exc, RowSecurityCompileError):
                raise WorkloadRebindRefusal("rls_compile_refused") from exc
            if isinstance(exc, (SemanticBindingError, ValueError)):
                raise WorkloadRebindRefusal("fact_group_mismatch") from exc
        else:
            if isinstance(exc, HTTPException):
                code = (
                    "default_filter_invalid"
                    if getattr(exc, "error_code", None) == "PERSONA_DEFAULT_FILTER_INVALID"
                    else "persona_denied"
                )
                raise WorkloadRebindRefusal(
                    code, status_code=exc.status_code, original_exception=exc,
                ) from exc
            if isinstance(exc, (SemanticBindingError, ValueError)):
                raise WorkloadRebindRefusal("query_rebind_refused") from exc
        raise exc
    bound, compiled_rls = prepared.bound, prepared.compiled_rls
    try:
        await _validate_cross_source_user_mapping_compatibility(
            bound, db, compiled_rls,
        )
    except HTTPException as exc:
        if compiled_rls is not None and compiled_rls.mapping_source_ids:
            raise WorkloadRebindRefusal(
                "mapping_source_unsupported", status_code=exc.status_code,
                original_exception=exc,
            ) from exc
        raise WorkloadRebindRefusal(
            "query_rebind_refused", status_code=exc.status_code,
            original_exception=exc,
        ) from exc
    except ValueError as exc:
        raise WorkloadRebindRefusal("query_rebind_refused") from exc

    # Column security is decided while binding over the persona's surface
    # (bind_query_with_persona_surface); no second check after binding.
    return ReboundWorkload(bound=bound)


def _rename_binding_identity(
    bound, references, *, check_wildcard_projection: bool = False,
) -> str | None:
    """Use the binder's per-input and wildcard projection identities."""
    from src.api.field_surface import _field_surface_from_bound
    from src.logging.usage_trace import workload_binding_identity

    projection_passthrough_proven = False
    if bound.has_passthrough_expressions and not bound.logical_query.has_function_grain:
        # A bare projection with AS can be marked passthrough by the
        # renderer even though the binder resolves its input completely.
        passthrough = [
            item for item in bound.logical_query.select_expressions
            if item.classification == "passthrough" and not item.composable
        ]
        try:
            projection_passthrough_proven = all(
                isinstance(parse_one(item.raw_text, read="postgres").unalias().unnest(), exp.Column)
                for item in passthrough
            )
        except (errors.ParseError, errors.TokenError):
            return None
    identity = workload_binding_identity(bound, projection_passthrough_proven=projection_passthrough_proven)
    if identity is None:
        return None
    inputs = []
    maps = (bound.aggregate_measure_inputs, bound.bare_measure_inputs)
    for ref in references:
        by_role = [
            sorted({str(measure.id) for name, measure in bindings.items()
                    if name.lower() == ref.name and getattr(measure, "id", None)})
            for bindings in maps
        ]
        ids = set().union(*by_role)
        if len(ids) != 1 or (ref.expected_measure_id is not None and ids != {str(ref.expected_measure_id)}):
            return None
        inputs.append(by_role)
    wildcard_projection = None
    if check_wildcard_projection:
        if not bound.logical_query.select_star or bound.logical_query.select_expressions:
            return None
        surface = _field_surface_from_bound(bound)
        if (
            len(surface.dimensions) != len(surface.dimension_names)
            or len(surface.measures) != len(surface.measure_names)
            or (not surface.dimensions and not surface.measures)
        ):
            return None
        wildcard_projection = (
            list(zip(surface.dimensions, surface.dimension_names)),
            list(zip(surface.measures, surface.measure_names)),
        )
    return sha256(json.dumps((identity, inputs, wildcard_projection)).encode()).hexdigest()


async def bind_recorded_workloads(
    db: AsyncSession, body: WorkloadBindRequest, *, binding_identities: list[str | None] | None = None,
) -> list[bool]:
    """The same bind judgment for publication and in-flight miss accounting.

    The request pin is local to this call, never a serving-cache insertion.
    Query text is the recorded request, with its original protocol. A policy
    change selects work here; only the persona's binder decides validity.
    No routing, rewriting, source I/O, or result execution takes place.
    """
    model = await db.get(Model, body.model_id)
    if model is None:
        if binding_identities is not None:
            binding_identities.extend([None] * len(body.queries))
        return [False] * len(body.queries)
    if any(query.principal is None or query.caller is None for query in body.queries):
        raise HTTPException(status_code=409, detail=(
            "The original caller and policy subject are required for workload binding."
        ))
    check_public = binding_identities is not None and any(
        query.check_public_persona and _is_rename_probe(query) for query in body.queries
    )
    # Per-caller row policies need an authenticated policy subject, which a
    # public definition does not retain. A persona-only bind cannot prove them.
    has_row_policy = check_public and await db.scalar(select(exists().where(
        RowSecurityRule.model_id == model.id, RowSecurityRule.is_enabled.is_(True),
    )))
    verdicts = []
    with workload_binding_snapshot(model, body.snapshot, body.version_id, body.deploy_epoch):
        for query in body.queries:
            if binding_identities is not None:
                binding_identities.append(None)
            if query.check_public_persona and (has_row_policy or not check_public or not _is_rename_probe(query)):
                verdicts.append(False)
                continue
            try:
                rebound = await rebind_recorded_workload(
                    db, model, body.model_id, query, public_surface=query.check_public_persona,
                )
            except WorkloadRebindRefusal as exc:
                if (
                    exc.original_exception is not None
                    and exc.status_code not in {400, 403, 404, 409, 422}
                ):
                    raise exc.original_exception
                detail = getattr(exc.original_exception, "detail", None)
                if (
                    binding_identities is not None
                    and query.check_wildcard_projection
                    and not query.rename_references
                    and query.persona_id is not None
                    and exc.code == "persona_denied"
                    and exc.status_code == 403
                    and isinstance(detail, dict)
                    and detail.get("error_code") == _PERSONA_DENY_ERROR_CODE
                ):
                    binding_identities[-1] = WILDCARD_PERSONA_DENIED_IDENTITY
                verdicts.append(False)
            else:
                required = {str(measure_id) for measure_id in query.required_measure_ids}
                resolved = {str(measure.id) for measure in rebound.bound.resolved_measures} if required else set()
                proved = required <= resolved
                verdicts.append(proved)
                if proved and binding_identities is not None:
                    from src.logging.usage_trace import workload_binding_identity

                    binding_identities[-1] = (
                        _rename_binding_identity(
                            rebound.bound, query.rename_references,
                            check_wildcard_projection=query.check_wildcard_projection,
                        )
                        if _is_rename_probe(query) else workload_binding_identity(rebound.bound)
                    )
    return verdicts


_Result = TypeVar("_Result")


async def within_caller_deadline(request: Request | None, work: Awaitable[_Result]) -> _Result:
    """Stop an internal batch once its caller has stopped waiting for it.

    Callers give up after ``WORKLOAD_BIND_TIMEOUT_SECONDS``. A batch that ran
    on after that could never be returned, and it slowed every interactive
    query sharing this process.
    """
    upstream = received_deadline(request.headers.get(NAMED_SET_DEADLINE_HEADER)) if request else None
    deadline = binding_deadline(get_settings().WORKLOAD_BIND_TIMEOUT_SECONDS, upstream)
    try:
        async with deadline_timeout(deadline):
            return await work
    except TimeoutError as exc:
        raise HTTPException(
            status_code=503, detail="The batch did not finish before its caller's deadline.",
        ) from exc


@router.post("/internal/workload-bind", response_model=WorkloadBindResponse)
async def workload_bind(
    body: WorkloadBindRequest,
    current_user: CurrentUser = Depends(require_service_scope(SCOPE_WORKLOAD_BIND)),
    request: Request = None,
) -> WorkloadBindResponse:
    return await within_caller_deadline(request, _workload_bind(body, current_user))


async def _workload_bind(body: WorkloadBindRequest, current_user: CurrentUser) -> WorkloadBindResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await load_authorized_model(
            db, current_user, model_id=body.model_id, service_scope_verified=True,
        )
        if any(_is_rename_probe(query) for query in body.queries):
            # Publication releases its lock before this call. Each binder
            # batch must see the captured policy, even if a concurrent policy
            # edit is subsequently reverted before publication reacquires it.
            await acquire_model_definition_lock(db, body.model_id)
            governance = await snapshot_governance(body.model_id, db)
            if workload_governance_digest(governance) != body.rename_governance_digest:
                raise HTTPException(status_code=409, detail="Measure rename access policies changed")
        identities = [] if body.include_binding_identities else None
        verdicts = await bind_recorded_workloads(db, body, binding_identities=identities)
        return WorkloadBindResponse(
            verdicts=verdicts, binding_identities=identities,
            required_measures_checked=True if any(query.required_measure_ids for query in body.queries) else None,
            rename_references_checked=True if any(query.rename_references for query in body.queries) else None,
            wildcard_projections_checked=True if any(query.check_wildcard_projection for query in body.queries) else None,
        )
    raise HTTPException(status_code=500, detail="DB session exhausted")
