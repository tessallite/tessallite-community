"""Validate the governed preparation and admission decision without execution."""
from __future__ import annotations

from typing import Any, Optional

from fastapi import HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

import src.api.composed_query as composed_query
import src.api.governed_query as _owner_api_governed_query
import src.api.query_contracts as _owner_api_query_contracts
import src.api.query_failure_log as _owner_api_query_failure_log
import src.api.query_parameters as _owner_api_query_parameters
import src.ir.logical_query as _owner_ir_logical_query
from shared.auth.middleware import CurrentServiceUser, CurrentUser
from shared.pocket.predicate_data import predicate_value_json
from src.api._sql_disclosure import row_security_misconfigured_detail
from src.api.field_compatibility import _compatibility_warning_messages
from src.api.query_contracts import DeployedSnapshotConflict, ExecuteRequest, ValidateResponse
from src.api.query_parameters import (
    _route_for_grouping_sets,
    _validate_force_route,
    _validate_grouping_sets,
)
from src.api.result_column_roles import bound_dimension_types
from src.ir.logical_query import SemanticBindingError, UnsupportedComposedQueryError
from src.parsing.sql_parser import GroupByError, SyntaxErrorInSQL
from src.routing.pocket_population_predicates import population_filter
from src.security import Principal, RowSecurityCompileError


def _raise_if_pocket_validation_unavailable(
    current_user: CurrentUser | None, exc: HTTPException | None = None,
) -> None:
    if not (
        isinstance(current_user, CurrentServiceUser)
        and current_user.service_principal == "pocket-refresh"
    ):
        return
    if exc is None or exc.status_code in (408, 429) or exc.status_code >= 500:
        raise HTTPException(status_code=503, detail="Pocket validation is temporarily unavailable.")


def _persona_refusal_validate_response(
    exc: HTTPException, warnings: list[str],
) -> ValidateResponse:
    """A persona refusal on /validate, as the persona check wrote it.

    Field compatibility is not evaluated for a refused query, and the response
    names none of its fields: either would describe what the caller was just
    refused.
    """
    detail = exc.detail if isinstance(exc.detail, dict) else {"message": str(exc.detail)}
    return ValidateResponse(
        ok=False,
        errors=[detail.get("message", str(exc.detail))],
        warnings=warnings,
    )


def _pocket_creator_refusal_response(
    exc: HTTPException, warnings: list[str], current_user: CurrentUser | None,
) -> ValidateResponse:
    _raise_if_pocket_validation_unavailable(current_user, exc)
    if (
        isinstance(current_user, CurrentServiceUser)
        and current_user.service_principal == "pocket-refresh"
        and current_user.pocket_creator_context
        and getattr(exc, "denied_object_name", None)
    ):
        return ValidateResponse(
            ok=False, error_type="pocket_creator_access_revoked",
            errors=[
                (
                    "Pocket creator lost access to one or more pocket columns: "
                    if "," in str(exc.denied_object_name)
                    else "Pocket creator lost access to column "
                )
                + str(exc.denied_object_name)
            ], warnings=warnings,
        )
    return _persona_refusal_validate_response(exc, warnings)


def _snapshot_validation_refusal(message: str, warnings: list[str]) -> ValidateResponse:
    return ValidateResponse(
        ok=False, error_type="deployed_snapshot_unavailable", errors=[message], warnings=warnings,
    )


def _validation_filters(filters) -> list[dict[str, Any]]:
    return [
        {
            "dimension_name": predicate["column_name"],
            "operator": predicate["operator"],
            **predicate_value_json(predicate),
        }
        for predicate in map(population_filter, filters)
    ]


async def _handle_validate(
    body: ExecuteRequest,
    db: AsyncSession,
    persona_id: Optional[str] = None,
    persona: Any | None = None,
    principal: Principal | None = None,
    current_user: CurrentUser | None = None,
) -> ValidateResponse:
    """Parse + bind only. Returns errors gracefully without raising."""
    # The request-shape checks Execute and Explain run at their boundary.
    try:
        _validate_force_route(body.force_route)
        _validate_grouping_sets(body.grouping_sets, body.force_route)
    except HTTPException as e:
        detail = e.detail if isinstance(e.detail, dict) else {"message": str(e.detail)}
        return ValidateResponse(ok=False, errors=[detail.get("message", str(e.detail))])
    body = _route_for_grouping_sets(body)
    # Bind model parameters before parse (F-029-01). A parameter resolution
    # failure is a validation error, surfaced gracefully (no raise).
    try:
        await _owner_api_query_parameters._bind_query_parameters(
            body, db, persona_id, persona=persona, principal=principal,
            bearer=getattr(current_user, "raw_token", "") or "",
            user_identity=principal.user_identity if principal is not None else "",
            tenant_id=getattr(current_user, "tenant_id", ""),
        )
    except DeployedSnapshotConflict as exc:
        return _snapshot_validation_refusal(exc.detail["detail"], [])
    except HTTPException as e:
        _raise_if_pocket_validation_unavailable(current_user, e)
        if isinstance(e.detail, dict) and e.detail.get("error_type") == "query_parameter_invalid":
            return ValidateResponse(
                ok=False, error_type="query_parameter_invalid", errors=[e.detail["message"]],
            )
        return ValidateResponse(ok=False, errors=[str(e.detail)])

    try:
        logical_query = _owner_api_query_parameters._parse(body)
    except GroupByError as e:
        return ValidateResponse(ok=False, errors=[str(e)])
    except SyntaxErrorInSQL as e:
        return ValidateResponse(ok=False, errors=[str(e)])
    except ValueError:
        # Bug-6553: unexpected ValueError stays generic.
        _raise_if_pocket_validation_unavailable(current_user)
        return ValidateResponse(ok=False, errors=["Parse failed"])
    except Exception:
        # Bug-6553: non-parse exceptions -> generic message (no detail leak).
        _owner_api_query_failure_log.logger.exception("Unexpected error during query parse (validate)")
        _raise_if_pocket_validation_unavailable(current_user)
        return ValidateResponse(ok=False, errors=["Internal server error during query parse"])

    warnings = list(getattr(logical_query, "syntax_warnings", []) or [])
    if current_user is not None:
        try:
            independent = await composed_query._is_independent_totals_request(
                body, logical_query, db, persona,
            )
            composed = None
            if independent:
                for part in await composed_query._independent_total_requests(body, logical_query, db, persona):
                    result = await _handle_validate(
                        part, db, persona_id=persona_id, persona=persona,
                        principal=principal, current_user=current_user,
                    )
                    if not result.ok:
                        return result
                    warnings.extend(result.warnings)
                warnings = list(dict.fromkeys(warnings))
            else:
                _, composed = await composed_query._prepare_composed_request(
                    body, logical_query, db,
                    principal=principal, current_user=current_user,
                    service_scope_verified=True,
                    user_identity=principal.user_identity if principal is not None else current_user.email,
                    tenant_id=current_user.tenant_id, persona=persona,
                )
        except DeployedSnapshotConflict as exc:
            return _snapshot_validation_refusal(exc.detail["detail"], warnings)
        except HTTPException as exc:
            detail = exc.detail if isinstance(exc.detail, dict) else {"message": str(exc.detail)}
            message = (
                "Selected fields are not available for the current persona."
                if detail.get("error_code") == "PERSONA_OBJECT_NOT_INCLUDED"
                else str(detail.get("message", "Query refused"))
            )
            _raise_if_pocket_validation_unavailable(current_user, exc)
            return ValidateResponse(
                ok=False, errors=[message], warnings=warnings,
                error_type=(detail.get("error_type")
                            if detail.get("error_type") == "composed_query_unsupported" else None),
            )
        if independent or composed is not None:
            return ValidateResponse(
                ok=True, errors=[], warnings=warnings,
                requested_measures=list(logical_query.requested_measures or []),
                requested_dimensions=list(logical_query.requested_dimensions or []),
                query_fingerprint=logical_query.query_fingerprint,
                grain=list(logical_query.grain or []),
                limit=logical_query.limit,
                offset=logical_query.offset,
                has_distinct=logical_query.has_distinct,
                filters=_validation_filters(logical_query.filters),
            )
    # The same stages and admission decision as Execute; only the refusal is
    # written into the response body instead of raised.
    preparation_failure = None
    try:
        prepared = await _owner_api_governed_query._prepare_request_stages(
            logical_query, body, db, principal=principal,
            persona=persona, persona_id=persona_id, current_user=current_user,
        )
    except _owner_api_governed_query.GovernedPreparationError as failure:
        e = failure.cause
        if failure.stage in {"bind", "fact_group"} and isinstance(e, UnsupportedComposedQueryError):
            detail = _owner_api_query_contracts._composed_query_unsupported_detail(e)
            return ValidateResponse(
                ok=False, errors=[detail["message"]], warnings=warnings, error_type=detail["error_type"],
            )
        if failure.stage == "bind":
            if isinstance(e, _owner_ir_logical_query.DeployedSnapshotUnavailableError):
                return _snapshot_validation_refusal(str(e), warnings)
            if isinstance(e, SemanticBindingError):
                return ValidateResponse(
                    ok=False,
                    error_type=e.error_type if isinstance(e, _owner_ir_logical_query.InvalidBetweenBoundsError) else None,
                    errors=[str(e)], warnings=warnings,
                )
            if isinstance(e, HTTPException):
                return _pocket_creator_refusal_response(e, warnings, current_user)
            _owner_api_query_failure_log.logger.error(
                "Unexpected bind error during query validation", exc_info=e,
            )
            _raise_if_pocket_validation_unavailable(current_user)
            return ValidateResponse(
                ok=False, error_type="query_planning_failed",
                errors=["The query could not be validated for this model."], warnings=warnings,
            )
        if failure.stage == "persona" and isinstance(e, HTTPException):
            return _pocket_creator_refusal_response(e, warnings, current_user)
        if failure.stage == "augmentation" and isinstance(e, HTTPException):
            # Caption columns and grouping sets refuse as Execute does.
            _raise_if_pocket_validation_unavailable(current_user, e)
            detail = e.detail if isinstance(e.detail, dict) else {"message": str(e.detail)}
            return ValidateResponse(
                ok=False, errors=[detail.get("message", str(e.detail))], warnings=warnings,
            )
        if failure.stage != "fact_group":
            # Default-filter failures retain their existing propagation.
            raise e
        preparation_failure = e

    try:
        if preparation_failure is not None:
            raise preparation_failure
        prepared = await _owner_api_governed_query.admit_governed_preparation(
            prepared, body, db, principal=principal, current_user=current_user,
        )
    except _owner_api_governed_query.FieldCompatibilityRefusal as refusal:
        bound, field_compatibility = prepared.bound, refusal.feedback
        return ValidateResponse(
            ok=False,
            errors=[
                issue.message for issue in field_compatibility.issues
                if issue.severity == "error"
            ],
            warnings=warnings,
            requested_measures=[m.name for m in bound.resolved_measures],
            requested_dimensions=[d.name for d in bound.resolved_dimensions],
            query_fingerprint=logical_query.query_fingerprint,
            filters=_validation_filters(bound.resolved_filters),
            grain=logical_query.grain,
            limit=logical_query.limit,
            has_unresolvable_where=logical_query.has_unresolvable_where,
            has_complex_sql=logical_query.has_complex_sql,
            select_star=logical_query.select_star,
            from_tables=logical_query.from_tables,
            field_compatibility=field_compatibility,
        )
    except RowSecurityCompileError as e:
        return ValidateResponse(
            ok=False,
            errors=[row_security_misconfigured_detail(e, surface="/validate")["message"]],
            warnings=warnings,
        )
    except _owner_ir_logical_query.DeployedSnapshotUnavailableError as exc:
        return _snapshot_validation_refusal(str(exc), warnings)
    except SemanticBindingError as e:
        return ValidateResponse(
            ok=False,
            error_type=e.error_type if isinstance(e, _owner_ir_logical_query.InvalidBetweenBoundsError) else None,
            errors=[str(e)], warnings=warnings,
        )
    except HTTPException as e:
        if preparation_failure is None and e.status_code != status.HTTP_422_UNPROCESSABLE_CONTENT:
            # An operational admission failure (the deployed version cannot
            # be read) keeps its HTTP status, as on Execute.
            raise
        detail = e.detail if isinstance(e.detail, dict) else {"message": str(e.detail)}
        _raise_if_pocket_validation_unavailable(current_user, e)
        return ValidateResponse(
            ok=False,
            error_type=(_owner_api_governed_query.RLS_CROSS_SOURCE_MAPPING_ERROR_TYPE
                        if detail.get("error_type") == _owner_api_governed_query.RLS_CROSS_SOURCE_MAPPING_ERROR_TYPE else None),
            errors=[detail.get("message", str(e.detail))], warnings=warnings,
        )
    bound, field_compatibility = prepared.bound, prepared.field_compatibility

    if field_compatibility is not None and field_compatibility.status == "not_analyzed":
        warnings = [
            *warnings,
            *[
                issue.message for issue in field_compatibility.issues
                if issue.severity == "warning"
            ],
        ]
    else:
        warnings = [*warnings, *_compatibility_warning_messages(field_compatibility)]

    return ValidateResponse(
        ok=True,
        errors=[],
        warnings=warnings,
        requested_measures=[m.name for m in bound.resolved_measures],
        requested_dimensions=[d.name for d in bound.resolved_dimensions],
        dimension_types=await bound_dimension_types(bound, [d.name for d in bound.resolved_dimensions], db),
        query_fingerprint=logical_query.query_fingerprint,
        filters=_validation_filters(bound.resolved_filters),
        grain=logical_query.grain,
        limit=logical_query.limit,
        offset=logical_query.offset,
        has_distinct=logical_query.has_distinct,
        has_unresolvable_where=logical_query.has_unresolvable_where,
        has_complex_sql=logical_query.has_complex_sql,
        select_star=logical_query.select_star,
        from_tables=logical_query.from_tables,
        field_compatibility=field_compatibility,
    )
