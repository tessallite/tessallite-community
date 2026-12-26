"""Release physical query diagnostics under the model's authoring entitlement.

The compiled SQL includes physical identifiers and row-security predicates.
Keep full diagnostics on internal execution and cache entries, then apply the
authenticated caller's entitlement when building the HTTP response.
"""
from __future__ import annotations

import contextvars
import logging
import re
from typing import Any, TypedDict
from uuid import UUID

from fastapi import HTTPException

from shared.auth.middleware import (
    CurrentEmbedUser,
    CurrentServiceUser,
    is_human_tenant_admin_or_system_admin,
)
from shared.auth.project_access import effective_binding_role
from shared.auth.roles import PROJECT_MODELER_ROLE, project_role_level
from shared.auth.service_principal import SCOPE_POCKET_REFRESH
from shared.connection_behaviour import ARITHMETIC, AVERAGE, EMPTY_TEXT, NULLS, TEXT, TEXT_EQUALITY, TIME_ZONE
from shared.db.models import Model
from src.api.query_contracts import ExecuteResponse, ExplainResponse, PipelineTrace, QueryPartRoute
from src.ir.logical_query import RouteDecision
from src.routing.cross_connection_parity import UNRESOLVED_SOURCE_REASON

# Minimum PROJECT-BINDING role allowed to see physical rewritten SQL.
PHYSICAL_SQL_MIN_ROLE = PROJECT_MODELER_ROLE

logger = logging.getLogger(__name__)

# Bug-8809. Stable machine token for "a row-security rule on this model cannot
# be compiled". Clients branch on this, never on the sentence.
ROW_SECURITY_MISCONFIGURED_ERROR_TYPE = "row_security_misconfigured"
ROW_SECURITY_SCOPE_ERROR_TYPE = "row_security_scope"


async def may_disclose_physical_sql(
    db: Any,
    current_user: Any,
    *,
    project_id: UUID | str | None,
    model_id: UUID | str | None,
) -> bool:
    """True iff *current_user* is entitled to see this model's physical SQL.

    Human administrators retain their authoring access. Other users need a
    persisted modeller-or-higher binding for the model. The pocket-refresh
    scope also authorizes compilation for pocket, Named Query and aggregate
    builds. Route admission is checked by the caller.

    Bug-11702: a binding belongs to an authenticated identity. An embed
    token's ``user_id`` is the ``user_identity`` text chosen when the token
    was minted, a display value, so it never selects a binding: a token
    minted with a modeller's email must not inherit that modeller's rights.
    """
    if current_user is None:
        return False
    if is_human_tenant_admin_or_system_admin(current_user):
        return True
    if isinstance(current_user, CurrentEmbedUser):
        return False
    if isinstance(current_user, CurrentServiceUser):
        return SCOPE_POCKET_REFRESH in current_user.service_scopes
    if project_id is None or model_id is None:
        # Cannot resolve a binding -> cannot prove entitlement.
        return False
    try:
        role = await effective_binding_role(
            db, current_user.user_id,
            project_id=UUID(str(project_id)), model_id=UUID(str(model_id)),
            current_user=current_user,
        )
    except HTTPException:
        return False
    except Exception:
        # Any failure to PROVE entitlement withholds. A disclosure gate must
        # never open because a lookup errored.
        return False
    return role is not None and project_role_level(role) <= project_role_level(PHYSICAL_SQL_MIN_ROLE)


_PARITY_FAMILY_LABELS = {
    TEXT: "text comparison and ordering",
    TEXT_EQUALITY: "text comparison",
    NULLS: "NULL ordering",
    EMPTY_TEXT: "handling of empty text",
    AVERAGE: "averages",
    ARITHMETIC: "arithmetic",
    TIME_ZONE: "time zones",
}
_MEASURED_PARITY = re.compile(
    r"is answered differently by its storing database than by the source \(measured: ([a-z_, ]+)\)"
)
_UNPROVEN_PARITY_SUBJECTS = {
    "materialized logarithm, truncated-quotient or Redshift division and rounding values could not be proven":
        "logarithms, division and rounding",
    "materialized function semantics are unproven": "materialized function behaviour",
    "floating-point comparison behaviour for ": "floating-point comparisons",
    "security column's pinned type could not be proven": "row-security column types",
    "row-security column's numeric type could not be proven": "row-security column types",
    "new connection test to measure AVG behaviour": "averages",
    UNRESOLVED_SOURCE_REASON: "arithmetic",
    "new connection test to measure guarded division behaviour": "arithmetic",
}
_UNPROVEN_PARITY = re.compile(r"\(unproven parity: ([a-z_, ]+)\)")
_UNPROVEN_PARITY_LABELS = {
    "text_column_collation": "text column collation",
    "row_security_column_collation": "row-security column collation",
}


def consumer_route_reason(
    route_type: str, reason: str, security_rules_applied: list[str], *,
    force_route: str | None = None, period_cells_route: str | None = None,
    part_routes: list[QueryPartRoute] | None = None, comparison_unavailable: bool = False,
    aggregate_skipped_reasons: list[str] | None = None,
) -> str:
    """Summarize the route using facts that can be released to consumers."""
    if route_type == "aggregate":
        summary = "An aggregate covered the requested grain and measures."
    elif route_type == "pocket":
        summary = "A pocket matched the query fingerprint and filters."
    elif route_type == "source":
        if force_route == "source":
            summary = "The request selected the source route."
        elif force_route == "raw":
            summary = "The source route was selected because the requested raw route could not serve the query."
        else:
            from src.routing.aggregate_matcher import AggregateSkipReason

            skips = aggregate_skipped_reasons or ()
            if AggregateSkipReason.MODEL_DISABLED in skips:
                summary = "The source answered because the model is disabled."
            elif AggregateSkipReason.AGGREGATIONS_DISABLED in skips:
                summary = "The source answered because aggregations are disabled for this model."
            elif AggregateSkipReason.INVALID_SEMANTIC_OBJECTS in skips:
                summary = "The source answered because the query uses an invalid semantic object."
            else:
                summary = "The source route was selected because no accelerator could serve the query."
            # The parity owner includes a machine-readable list of measured
            # behaviour families in its diagnostic. Render only known families.
            families = {
                family for match in _MEASURED_PARITY.finditer(reason)
                for family in match[1].split(", ")
            }
            differences = [label for family, label in _PARITY_FAMILY_LABELS.items() if family in families]
            if differences:
                summary = (
                    "The source route was selected because the source and acceleration "
                    "connections differ in " + ", ".join(differences) + "."
                )
            unproven = dict.fromkeys(
                label for marker, label in _UNPROVEN_PARITY_SUBJECTS.items()
                if marker in reason and "(constitution 4.17)" in reason
            )
            subjects = {
                subject for match in _UNPROVEN_PARITY.finditer(reason)
                for subject in match[1].split(", ")
            }
            unproven.update(dict.fromkeys(
                label for subject, label in _UNPROVEN_PARITY_LABELS.items() if subject in subjects
            ))
            if unproven:
                summary += (
                    " Equivalent source and acceleration behaviour could not be proven for "
                    + ", ".join(unproven) + "."
                )
    elif route_type == "raw":
        summary = "The raw route could serve the requested detail rows."
    elif route_type == "composite":
        if period_cells_route in {"aggregate", "pocket", "source"}:
            summary = f"Time comparison used report values from the {period_cells_route} and periods from the source."
        else:
            summary = "Composition uses separately governed query parts."
            if part_routes:
                summary += " Part routes: " + ", ".join(part.route_type for part in part_routes) + "."
    elif route_type == "named_query":
        summary = "A materialised Named Query served the request."
    else:
        summary = "The query used the selected route."
    if route_type == "source":
        from src.routing.aggregate_matcher import AGGREGATE_METADATA_UNAVAILABLE_REASON

        if AGGREGATE_METADATA_UNAVAILABLE_REASON in reason:
            summary = "The source answered because aggregate metadata could not be read."
    if security_rules_applied:
        summary += " Row security applied."
    if comparison_unavailable:
        from src.rewrite.period_operations import UNPROVEN_COUNTERPART_NOTE

        summary += " " + UNPROVEN_COUNTERPART_NOTE
    return summary


class RouteDiagnostics(TypedDict):
    reason: str
    aggregate_id: str | None
    pocket_id: str | None


def project_route_diagnostics(
    route: RouteDecision | ExecuteResponse, security_rules_applied: list[str], *, entitled: bool,
    force_route: str | None = None, period_cells_route: str | None = None,
) -> RouteDiagnostics:
    reason = str(route.reason)
    if not entitled:
        reason = consumer_route_reason(
            str(route.route_type), reason, security_rules_applied,
            force_route=force_route, period_cells_route=period_cells_route,
            aggregate_skipped_reasons=(
                route._aggregate_skipped_reasons if isinstance(route, ExecuteResponse)
                else getattr(route, "aggregate_skipped_reasons", None)
            ),
            part_routes=route.part_routes if isinstance(route, ExecuteResponse) else None,
            comparison_unavailable=bool(getattr(route, "comparison_unavailable", False)),
        )
    return {
        "reason": reason,
        "aggregate_id": str(route.aggregate_id) if entitled and route.aggregate_id else None,
        "pocket_id": str(route.pocket_id) if entitled and route.pocket_id else None,
    }


def _consumer_trace(trace: PipelineTrace, reason: str) -> PipelineTrace:
    """Keep logical pipeline steps while withholding physical diagnostics."""
    steps = []
    for step in trace.steps:
        if step.stage == "router":
            step = step.model_copy(update={
                "detail": reason,
                "data": {k: v for k, v in step.data.items() if k in {
                    "route_type", "aggregate_skipped_reasons", "pocket_skipped_reason",
                }},
            })
        elif step.stage == "rewriter":
            step = step.model_copy(update={
                "detail": "Generated SQL for the selected route.",
                "data": {},
            })
        steps.append(step)
    return PipelineTrace(steps=steps)


async def disclose_execute_response(
    result: ExecuteResponse, db: Any, current_user: Any, *, model: Model,
    force_route: str | None, internal_lineage: bool = False, internal_kpi: bool = False,
    mcp: bool = False,
) -> ExecuteResponse:
    entitled = await may_disclose_physical_sql(
        db, current_user, project_id=model.project_id, model_id=model.id,
    )
    if internal_lineage:
        lineage = result.bound_source_columns
    elif entitled:
        lineage = await _authoring_lineage(result.bound_source_columns, db, current_user, model)
    else:
        lineage = None
    # MCP presents the reason as trusted guidance. Detailed author diagnostics
    # can include tenant-authored names even when the caller may read them.
    if entitled and not mcp:
        if lineage is result.bound_source_columns:
            return result
        return result.model_copy(update={"bound_source_columns": lineage})
    diagnostics = project_route_diagnostics(
        result, result.security_rules_applied, entitled=False, force_route=force_route,
        period_cells_route=result._period_cells_route,
    )
    # Cached results retain their full diagnostics for an entitled caller.
    return result.model_copy(update={
        "routed_sql": None,
        **diagnostics,
        "trace": _consumer_trace(result.trace, diagnostics["reason"]),
        "bound_source_columns": lineage,
        "executed_source_id": result.executed_source_id if internal_kpi else None,
        "receipt_origin": None,
    })


async def _authoring_lineage(
    lineage: list[dict[str, str]] | None, db: Any, current_user: Any, model: Model,
) -> list[dict[str, str]] | None:
    for model_id in {item["model_id"] for item in lineage or []} - {str(model.id)}:
        operand = await db.get(Model, UUID(model_id))
        if operand is None or not await may_disclose_physical_sql(
            db, current_user, project_id=operand.project_id, model_id=operand.id,
        ):
            return None
    return lineage


async def disclose_explain_response(
    result: ExplainResponse, db: Any, current_user: Any, *, model: Model,
    force_route: str | None,
) -> ExplainResponse:
    model_id = str(model.id)
    entitled = {
        model_id: await may_disclose_physical_sql(
            db, current_user, project_id=model.project_id, model_id=model.id,
        ),
    }
    steps = []
    for step in result.composition_steps:
        step_model_id = step.get("model_id")
        if step.get("role") == "source_fallback":
            step_model_id = model_id
        if step_model_id and step_model_id not in entitled:
            step_model = await db.get(Model, UUID(step_model_id))
            entitled[step_model_id] = step_model is not None and await may_disclose_physical_sql(
                db, current_user, project_id=step_model.project_id, model_id=step_model.id,
            )
        if entitled.get(step_model_id):
            steps.append(step)
            continue
        steps.append({
            **step,
            "rewritten_query": None,
            "aggregate_id": None,
            "pocket_id": None,
            "reason": consumer_route_reason(
                step["route_type"], step["reason"], step["security_rules_applied"],
                force_route=force_route, aggregate_skipped_reasons=step.get("aggregate_skipped_reasons"),
            ),
            "filter_columns_missing": [],
        })
    if entitled[model_id]:
        return result.model_copy(update={"composition_steps": steps}) if steps else result
    reason = consumer_route_reason(
        result.route_type, result.reason, result.security_rules_applied,
        force_route=force_route, aggregate_skipped_reasons=result.aggregate_skipped_reasons,
    )
    return result.model_copy(update={
        "rewritten_query": None,
        "materialization_key_checks": None,
        "materialization_source_schema": None,
        "pocket_function_semantics_version": None,
        "function_semantics_version": None,
        "named_query_population_contract_version": None,
        "historical_read_applied": None,
        "historical_read_tables": None,
        "reason": reason,
        "trace": _consumer_trace(result.trace, reason),
        "aggregate_id": None,
        "pocket_id": None,
        "filter_columns_missing": [],
        "composition_steps": steps,
    })


def row_security_misconfigured_detail(exc: Exception, *, surface: str) -> dict[str, str]:
    """Build the 422 body for an uncompilable row-security rule (Bug-8809).

    ``RowSecurityCompileError`` messages name the artefacts that failed to
    compile — ``invalid dimension path in row-security rule: 'customer.region'``,
    ``row-security mapping table UUID(...) not found``, ``unknown rule_type on
    rule <id>``. Every row-returning surface used to interpolate that message
    into the caller-visible detail, so an embed session (an anonymous,
    link-shareable credential that carries an RLS subject and therefore reaches
    the compiler on every query) learned dimension paths, rule ids and mapping
    table ids from a malformed rule.

    The caller gets the FACT and the remedy; the operator gets the specifics in
    the service log. ``error_type`` is the stable token consumers already branch
    on, so this is not a contract change for them.
    """
    logger.warning(
        "row-security rule failed to compile on %s: %s: %s",
        surface, type(exc).__name__, exc,
    )
    return {
        "message": (
            "A row-level security rule on this model is misconfigured and "
            "could not be compiled. The query was blocked (fail closed); ask "
            "a modeler to fix the rule's predicate."
        ),
        "error_type": ROW_SECURITY_MISCONFIGURED_ERROR_TYPE,
    }


def row_security_scope_detail(exc: Exception, *, surface: str) -> dict[str, str]:
    """The 422 body when the database could not apply row security inside a
    subquery or CTE the caller wrote: the field the rule filters on is not
    returned there, or is returned by more than one table. The rule is not
    broken; the statement's shape hides the field. The query is blocked
    (fail closed). The field is not named: it belongs to a security rule.
    """
    from shared.error_sanitizer import _sqlstate_of

    logger.warning(
        "row security could not be applied in the statement scope on %s: %s: %s",
        surface, type(exc).__name__, exc,
    )
    code = _sqlstate_of(exc)
    return {
        "message": (
            "Your row security could not be applied to this statement: a "
            "subquery or CTE in it does not return the field your row security "
            "filters on, or returns it from more than one table. The query was "
            "blocked to protect the data. Return that field from the subquery "
            "(once), or query the model directly."
            + (f" (Source error code {code}.)" if code else "")
        ),
        "error_type": ROW_SECURITY_SCOPE_ERROR_TYPE,
    }


# Whether the caller of the current request may read the source database's
# own error text: per MODEL, set once the caller and that model are known
# (``persona_gate.resolve_execution_persona``), from
# ``holds_technical_persona``. A composed request prepares operands of
# SEVERAL models in one request context; a single shared boolean disclosed a
# model's native error text under another model's entitlement (Bug-11217).
# Default: no entry, no disclosure.
_SOURCE_TEXT_ALLOWED: "contextvars.ContextVar[dict[str, bool]]" = contextvars.ContextVar(
    "tessallite_source_error_text_allowed_by_model", default={},
)


def allow_source_error_text(model_id: Any, allowed: bool) -> None:
    """Record for *model_id* whether this caller may read its source's own
    error text. Copy-on-write: child tasks of one request share the context,
    never a mutated dict."""
    current = _SOURCE_TEXT_ALLOWED.get()
    _SOURCE_TEXT_ALLOWED.set({**current, str(model_id): bool(allowed)})


def source_error_message(exc: BaseException, model_id: Any = None) -> str:
    """The reply text for a source error: the fixed message for its kind and
    the source's error code; for a caller with the model's technical persona,
    also the source's own message, so the error can be traced. The entitlement
    read is the EXECUTING model's own (Bug-11217): with several models
    prepared in one request and no model named, the answer is closed. Every
    caller's query-failure record keeps the full text.
    """
    from shared.error_sanitizer import _sqlstate_of, client_safe_error

    message = client_safe_error(exc)
    allowed_by_model = _SOURCE_TEXT_ALLOWED.get()
    if model_id is not None:
        allowed = allowed_by_model.get(str(model_id), False)
    else:
        allowed = (
            next(iter(allowed_by_model.values()))
            if len(allowed_by_model) == 1
            else False
        )
    # Bug-11265: native data exceptions can quote a value evaluated before
    # an RLS join removes its row. Technical metadata entitlement never grants
    # those values. Retain the safe explanation/code and the privileged log.
    # Bug-11303: an error whose kind the driver does not state (no SQLSTATE)
    # may be such a data exception, so its text is withheld too.
    sqlstate = _sqlstate_of(exc)
    if not allowed or not sqlstate or sqlstate.startswith("22"):
        return message
    native = str(getattr(exc, "orig", None) or exc).strip()
    if not native:
        return message
    return f"{message} Source message: {native[:2000]}"



def source_error_detail(
    exc: BaseException, model_id: Any = None, *, prefix: str = "",
) -> str | dict[str, str]:
    """Keep pool admission failures distinct at the HTTP boundary."""
    from shared.source_pool import SourcePoolExhaustedError

    message = prefix + source_error_message(exc, model_id=model_id)
    if isinstance(exc, SourcePoolExhaustedError):
        return {"error_type": "source_pool_exhausted", "message": message, "sqlstate": "53300"}
    return message
