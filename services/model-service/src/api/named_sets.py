"""Named Set CRUD + validation + preview + refresh routes."""
from __future__ import annotations

from types import SimpleNamespace

from typing import Annotated
from src.api._gateway import gateway_post
from src.api._field_surface import (
    bound_field_surface,
    draft_catalogue_requested,
    requested_query_scope,
    require_target_surface,
)
from src.auth.forwarding import forward_user_token

import json
import logging
import re
import time
from collections.abc import Awaitable, Callable, Collection, Mapping
from contextlib import aclosing
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from functools import partial
from hashlib import sha256
from typing import Any, Literal, TypeVar
from uuid import UUID, uuid4

import httpx
from anyio import BrokenWorkerProcess
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import JSONResponse
from sqlalchemy import delete as sa_delete, func as sa_func, or_, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm.exc import ObjectDeletedError

from shared.auth.project_access import load_scoped_record
from shared.auth.middleware import require_capability
from shared.config.bootstrap import system_snapshot_get
from shared.config.query_wait import source_query_wait_seconds
from shared.config.settings import get_settings
# Bug-8453: the single definition of the /execute row-security contract.
from shared.security.execute_contract import (
    RowSecurityDeniedError,
    execute_response_denied_all,
)
from shared.connector_qualify import safe_ident as _safe_ident
from shared.result_members import display_members
from shared.named_list_members import (
    distinct_list_members,
    mdx_member_value,
    normalize_number_member,
    query_list_members,
    query_member_values,
    require_complete_list_result,
)
from shared.db.models import (
    DataSource,
    Dimension,
    Measure,
    Model,
    ModelParameter,
    ModelVersion,
    NamedQuery,
    NamedSet,
    NamedSetDeletion,
    NamedSetUsage,
    NamedSetVersion,
    ProjectConnection,
)
from shared.db.session import get_tenant_db
from shared.error_sanitizer import SOURCE_QUERY_TIMED_OUT, integrity_constraint_name
from shared.named_object_names import (
    reference_spellings,
    validate_deployed_set_name,
    validate_set_name,
)
from shared.middleware.internal_bypass import (
    INTERNAL_BYPASS_HEADER,
    internal_request_headers,
    is_internal_request_header,
)
from shared.named_list_compiler import (
    CompilationError,
    compile_definition,
    explain_definition,
    missing_definition_error,
    stored_without_definition_notice,
    topn_count,
)
from shared.saved_query import recorded_list_query, saved_query_over_model, saved_query_persona_relations
from shared.semantic.model_alerts import reconcile_named_list_definition_alert
from shared.semantic.named_set_deadline import (
    NAMED_SET_DEADLINE_HEADER,
    binding_deadline,
    deadline_timeout,
    received_deadline,
)
from shared.semantic.named_set_references import named_set_reference_error
from shared.schemas.pydantic_models import (
    CertifyRequest,
    DeprecateRequest,
    EntityUsageCreate,
    EntityUsageResponse,
    NamedSetCertificationChange,
    NamedSetCertificationState,
    NamedSetCreate,
    NamedSetPreviewResponse,
    NamedSetPublishedCertification,
    NamedSetRecovery,
    NamedSetRefreshResponse,
    NamedSetResponse,
    NamedSetUpdate,
    NamedSetUpdateResponse,
    NamedSetValidateRequest,
    NamedSetValidateResponse,
    VersionResponse,
)
from src.api._model_lock import acquire_model_definition_lock
from src.api._named_set_recovery import (
    capture_related_records, restore_related_records, restore_replacement_links,
)
from shared.named_set_publication import (
    CERTIFICATION_DEPLOYMENT_KEY,
    CERTIFICATION_EVENT_KEY,
    CERTIFICATION_REPLAY_KEY,
    CERTIFICATION_STATUSES,
    CERTIFICATION_VERSION_KEY,
    DYNAMIC_BUILDER_TYPES as _DYNAMIC_BUILDER_TYPES,
    PUBLISHED_CERTIFICATION_KEY,
    NamedSetSnapshotInvalidError,
    ResolvedNamedSet,
    calculated_definition as _calculated_definition,
    certification_replay_matches,
    named_set_certification_history,
    resolve_served_named_sets,
)
from src.named_set_deploy_resolver import (
    clear_deleted_named_set_certifications,
    record_deleted_named_set_certifications,
)
from src.api._persona_scope import resolve_effective_persona
from src.api._validator_unavailable import router_refusal_text
from src.api import named_set_visibility
from src.api.named_set_worker import PreparationWorker, start_preparation_worker
from src.api.named_set_preparation import (
    expand_named_set_expression,
    named_set_dependency_names,
    prepare_named_set_probe,
)
from src.api.named_set_visibility import (
    ModelSurface,
    NamedSetSurface,
    named_set_binds_for_persona,
)
from src.api._scope import ensure_model_in_project, purge_entity_soft_references
from src.api.logs import query_activity_scope
from src.auth.middleware import CurrentUser, get_current_user
from src.auth.rbac import caller_has_role, require_role
from src.deployed_metadata import deployed_family
from src.named_query_validation import NamedQueryValidationError, parse_read_only_query
from shared.schemas.domains.governance_advanced import NAMED_SET_DEPLOYMENT_CONFLICT_DETAIL

log = logging.getLogger(__name__)
_settings = get_settings()

router = APIRouter(
    prefix="/projects/{project_id}/models/{model_id}/named-sets",
    tags=["named-sets"],
)


def _auto_compile(body_dict: dict, model_metadata: dict | None = None) -> dict:
    """If builder_definition is present, compile it to expression.

    For ``sql_fixed`` lists the expression stays empty — the query-router
    resolves these from the snapshot's builder_definition members, never via
    an MDX expression.
    """
    if body_dict.get("list_type") == "sql_fixed":
        # sql_fixed lists do not compile to MDX; expression stays empty.
        body_dict["expression"] = ""
        return body_dict

    builder_def = body_dict.get("builder_definition")
    if builder_def:
        try:
            compiled = compile_definition(builder_def, model_metadata)
            supplied = body_dict.get("expression")
            if supplied is not None and supplied.strip() != compiled:
                raise HTTPException(
                    status_code=422,
                    detail="The MDX expression must match the builder definition.",
                )
            body_dict["expression"] = compiled
        except CompilationError as exc:
            raise HTTPException(
                status_code=422,
                detail=f"Builder definition compilation failed: {exc}",
            )
    if not body_dict.get("expression"):
        raise HTTPException(
            status_code=422,
            detail="Either 'expression' or a valid 'builder_definition' is required",
        )
    return body_dict


async def _model_source_system(db, model_id: UUID) -> str | None:
    """Return the source connection type for named-set trust metadata.

    Named-list refreshes execute through the model's source binding. Keep the
    existing trust_meta field names, while treating the source label as
    best-effort metadata so a catalogue decoration failure cannot turn a
    successful named-set read into an API failure.
    """
    try:
        result = await db.execute(
            select(
                ProjectConnection.connection_type,
                DataSource.source_type,
            )
            .join(
                DataSource,
                DataSource.project_connection_id == ProjectConnection.id,
            )
            .where(DataSource.model_id == model_id)
            .order_by(DataSource.created_at, DataSource.id)
            .limit(1)
        )
        if hasattr(result, "first"):
            row = result.first()
        else:
            # A few lightweight API tests provide a scalar-only result stub.
            # Its first selected column is the same connection-type value we
            # prefer from a real two-column Row.
            row = result.scalar_one_or_none()
        if row is None:
            return None
        values = getattr(row, "_mapping", None)
        if isinstance(values, Mapping):
            return values.get("connection_type") or values.get("source_type")
        if isinstance(row, (tuple, list)):
            return row[0] or (row[1] if len(row) > 1 else None)
    except Exception:
        log.warning(
            "named-set trust metadata could not resolve source system for model %s",
            model_id,
            exc_info=True,
        )
    return None


def _named_set_trust_meta(
    named_set: NamedSet,
    source_system: str | None,
) -> dict[str, Any]:
    """Build the common trust metadata shape for a named-set response."""
    builder_definition = named_set.builder_definition
    last_refreshed_at = (
        builder_definition.get("last_refreshed_at")
        if isinstance(builder_definition, dict)
        else None
    )
    if isinstance(last_refreshed_at, datetime):
        last_refreshed_at = last_refreshed_at.isoformat()
    elif last_refreshed_at is not None:
        last_refreshed_at = str(last_refreshed_at)
    return {
        "last_refreshed_at": last_refreshed_at,
        "source_system": source_system,
        "owner": getattr(named_set, "owner_user_id", None) or "",
    }


_MEMBER_AXIS_RE = re.compile(r"\[([^\]]+)\]\.\[\1\](?:\.\[\1\])?\.Members")


def _resolve_bind_dimension(named_set: NamedSet) -> str | None:
    """Return the single dimension a named set is bound to, or None."""
    bd = named_set.builder_definition
    if bd and isinstance(bd.get("entity"), str) and bd["entity"].strip():
        return bd["entity"].strip()
    if bd and isinstance(bd.get("dimension"), str) and bd["dimension"].strip():
        return bd["dimension"].strip()
    dims = (named_set.dimensions or "").split(",")
    dims = [d.strip() for d in dims if d.strip()]
    if len(dims) == 1:
        return dims[0]
    expr = named_set.expression or ""
    m = _MEMBER_AXIS_RE.search(expr)
    if m:
        return m.group(1)
    return None


def _decorate_named_set_response(
    named_set: NamedSet,
    source_system: str | None,
    *,
    include_saved_query: bool = False,
    include_refresh_result: bool = False,
) -> NamedSetResponse:
    """Attach trust metadata without changing the persisted named-set shape."""
    response = NamedSetResponse.model_validate(named_set)
    if not include_refresh_result:
        response.builder_definition = _reader_builder_definition(
            response.builder_definition, include_saved_query=include_saved_query,
        )
    definition = response.builder_definition
    if named_set.list_type == "sql_fixed" and definition and definition.get("data_type") == "number":
        members = definition.get("members")
        if isinstance(members, list):
            response.builder_definition = {
                **definition,
                "members": [
                    str(member) if type(member) is int and abs(member) > 2**53 - 1 else member
                    for member in members
                ],
            }
    response.trust_meta = _named_set_trust_meta(named_set, source_system)
    response.bind_dimension = _resolve_bind_dimension(named_set)
    return response


def _named_set_identity_response(ns: NamedSet) -> NamedSetResponse:
    return NamedSetResponse(
        id=ns.id, model_id=ns.model_id, name=ns.name, scope=ns.scope,
        expression="", dimensions=None, display_name=None, description=None, display_folder=None,
        list_type=ns.list_type, certification_status=ns.certification_status,
        persona_visible=True, created_at=ns.created_at, updated_at=ns.updated_at,
    )


# ---------------------------------------------------------------------------
# sql_fixed builder_definition validation
# ---------------------------------------------------------------------------

# Import the control-character pattern from named_list_compiler.py so the
# create-time gate and the MDX compiler stay in lockstep if one is tightened.
from shared.named_list_compiler import _CONTROL_CHARS  # noqa: E402
from shared.db.transaction_release import release_task_sessions

# Per-member string length cap.
_MEMBER_VALUE_MAX_LEN = 1000


_VALID_BUILDER_TYPES = {"fixedMembers", "topN", "filter", "sql_query"}


async def _save_calculated_definition(
    definition: dict | None, model_id: UUID, db, *, current: dict | None = None,
) -> dict | None:
    authored = _calculated_definition(definition)
    if authored is None:
        return definition
    if current is not None and authored == _calculated_definition(current):
        authored = current
    return await _with_saved_query(authored, model_id, db)


def _reader_builder_definition(
    definition: dict | None, *, include_saved_query: bool = False,
) -> dict | None:
    """Keep refresh output private and retain authored fixed members."""
    if not isinstance(definition, dict) or definition.get("type") not in _DYNAMIC_BUILDER_TYPES:
        return definition
    private_fields = {"members", "refresh_context"}
    if not include_saved_query:
        private_fields.add("saved_query")
    return {key: value for key, value in definition.items() if key not in private_fields}


def _validate_sql_fixed_builder(
    builder_def: dict | None,
    *,
    member_cap: int,
) -> None:
    """Validate a ``sql_fixed`` builder_definition at create/update time.

    Accepts four definition types:
    - ``fixedMembers``: manual member entry (requires non-empty members).
    - ``topN``: dimension + measure + count + direction (members may be empty).
    - ``filter``: dimension + conditions (members may be empty).
    - ``sql_query``: free-hand SQL returning one column (members may be empty).

    Dynamic types (topN, filter, sql_query) are validly created with empty
    members — the modeler must refresh to compute them from the source data.

    Raises ``HTTPException`` (422) on any validation failure.
    """
    if not isinstance(builder_def, dict):
        raise HTTPException(
            status_code=422,
            detail="sql_fixed named lists require a builder_definition.",
        )

    btype = builder_def.get("type")
    if btype not in _VALID_BUILDER_TYPES:
        raise HTTPException(
            status_code=422,
            detail=(
                f"sql_fixed builder_definition type must be one of "
                f"{sorted(_VALID_BUILDER_TYPES)}; got {btype!r}."
            ),
        )

    # data_type field (required for all types)
    data_type = builder_def.get("data_type")
    if data_type not in ("string", "number"):
        raise HTTPException(
            status_code=422,
            detail=(
                "sql_fixed builder_definition requires 'data_type' to be "
                f"'string' or 'number'; got {data_type!r}."
            ),
        )

    # --- Type-specific validation ---

    if btype == "topN":
        _validate_topn_builder(builder_def)
        _validate_members_if_present(builder_def, member_cap)
        return

    if btype == "filter":
        _validate_filter_builder(builder_def)
        _validate_members_if_present(builder_def, member_cap)
        return

    if btype == "sql_query":
        _validate_sql_query_builder(builder_def)
        _validate_members_if_present(builder_def, member_cap)
        return

    # --- fixedMembers: original validation path ---

    # Dimension field
    dimension = builder_def.get("dimension")
    if not dimension or not isinstance(dimension, str) or not dimension.strip():
        raise HTTPException(
            status_code=422,
            detail="sql_fixed builder_definition requires a non-empty 'dimension' field.",
        )

    # Members list (required non-empty for fixedMembers)
    members = builder_def.get("members")
    if not isinstance(members, list) or len(members) == 0:
        raise HTTPException(
            status_code=422,
            detail="sql_fixed lists require a non-empty 'members' list.",
        )

    # Member count cap (config-driven)
    if len(members) > member_cap:
        raise HTTPException(
            status_code=422,
            detail=(
                f"sql_fixed member count ({len(members)}) exceeds the "
                f"configured cap ({member_cap})."
            ),
        )

    # Normalize and validate each member value.
    # The SQL-path resolver renders members as typed literals
    # (exp.Literal.string / .number). Dict-form members ({key, caption})
    # are an MDX-path construct; for sql_fixed, normalize them to plain
    # values (the key) so the persisted shape is resolver-compatible.
    normalized: list = []
    for i, member in enumerate(members, start=1):
        if isinstance(member, dict):
            if "key" not in member and "caption" not in member:
                raise HTTPException(status_code=422, detail=f"sql_fixed member {i} has no key.")
            value = member.get("key", member.get("caption"))
        else:
            value = member

        normalized.append(_normalize_sql_list_member(value, data_type, f"sql_fixed member {i}"))

    builder_def["members"] = distinct_list_members(normalized, include_null=True, numeric=data_type == "number")


def _normalize_sql_list_member(value: Any, data_type: str, label: str) -> Any:
    if value is None:
        return None
    text = str(value)
    if len(text) > _MEMBER_VALUE_MAX_LEN:
        raise HTTPException(
            status_code=422,
            detail=f"{label} exceeds the {_MEMBER_VALUE_MAX_LEN}-character limit.",
        )
    if _CONTROL_CHARS.search(text):
        raise HTTPException(status_code=422, detail=f"{label} contains control characters.")
    if data_type == "number":
        try:
            return normalize_number_member(value)
        except ValueError as exc:
            raise HTTPException(
                status_code=422, detail=f"{label} is a {exc}. Use a finite numeric value.",
            ) from exc
    return text


def _validate_topn_builder(builder_def: dict) -> None:
    """Validate topN-specific fields."""
    entity = builder_def.get("entity")
    if not entity or not isinstance(entity, str) or not entity.strip():
        raise HTTPException(
            status_code=422,
            detail="topN builder_definition requires a non-empty 'entity' (dimension name).",
        )
    measure = builder_def.get("measure")
    if not measure or not isinstance(measure, str) or not measure.strip():
        raise HTTPException(
            status_code=422,
            detail="topN builder_definition requires a non-empty 'measure' field.",
        )
    # Bug-7263: one count rule for every Top-N path (the MDX compiler owns
    # it): a whole number >= 1, booleans and fractions rejected. Normalised to
    # int so downstream SQL uses the exact integer.
    try:
        builder_def["count"] = topn_count(builder_def.get("count"))
    except CompilationError as exc:
        raise HTTPException(
            status_code=422, detail=f"topN builder_definition: {exc}",
        ) from exc
    direction = builder_def.get("direction", "top")
    if direction not in ("top", "bottom"):
        raise HTTPException(
            status_code=422,
            detail="topN builder_definition 'direction' must be 'top' or 'bottom'.",
        )


def _validate_filter_builder(builder_def: dict) -> None:
    """Validate filter-specific fields."""
    entity = builder_def.get("entity")
    if not entity or not isinstance(entity, str) or not entity.strip():
        raise HTTPException(
            status_code=422,
            detail="filter builder_definition requires a non-empty 'entity' (dimension name).",
        )
    conditions = builder_def.get("conditions")
    if not isinstance(conditions, list) or len(conditions) == 0:
        raise HTTPException(
            status_code=422,
            detail="filter builder_definition requires at least one condition.",
        )
    for i, cond in enumerate(conditions, start=1):
        if not isinstance(cond, dict):
            raise HTTPException(status_code=422, detail=f"Condition {i} must be an object.")
        if not cond.get("field"):
            raise HTTPException(status_code=422, detail=f"Condition {i} requires a 'field'.")
        if not cond.get("operator"):
            raise HTTPException(status_code=422, detail=f"Condition {i} requires an 'operator'.")
        if cond.get("value") is None or cond.get("value") == "":
            raise HTTPException(status_code=422, detail=f"Condition {i} requires a 'value'.")


def _validate_sql_query_builder(builder_def: dict) -> None:
    """Validate sql_query-specific fields (defense-in-depth DML rejection)."""
    query = builder_def.get("query")
    if not query or not isinstance(query, str) or not query.strip():
        raise HTTPException(
            status_code=422,
            detail="sql_query builder_definition requires a non-empty 'query' field.",
        )
    from sqlglot import exp

    try:
        tree = parse_read_only_query(query)
    except NamedQueryValidationError as exc:
        detail = str(exc).replace("definition_sql", "sql_query", 1)
        raise HTTPException(status_code=422, detail=detail) from exc
    if any(
        projection.is_star
        for select_node in tree.find_all(exp.Select)
        for projection in select_node.expressions
    ):
        raise HTTPException(
            status_code=422,
            detail="sql_query must name specific columns (SELECT * is not allowed).",
        )
    # A list is one column. Inspect its output, allowing a compound SELECT.
    while isinstance(tree, exp.SetOperation):
        tree = tree.left
    if isinstance(tree, exp.Select) and len(tree.expressions) != 1:
        raise HTTPException(
            status_code=422,
            detail=f"sql_query must return exactly one column; it returns {len(tree.expressions)}.",
        )


def _validate_members_if_present(builder_def: dict, member_cap: int) -> None:
    """For dynamic types, members are optional (empty until refreshed).

    If present and non-empty, validate count does not exceed the cap.
    """
    members = builder_def.get("members")
    if not isinstance(members, list) or len(members) == 0:
        builder_def.setdefault("members", [])
        return
    if len(members) > member_cap:
        raise HTTPException(
            status_code=422,
            detail=(
                f"Member count ({len(members)}) exceeds the configured cap ({member_cap})."
            ),
        )


def _validate_reference_name(
    name: object, list_type: str | None, *, persisted: bool = False,
) -> None:
    validator = validate_deployed_set_name if persisted else validate_set_name
    try:
        validator(name, list_type)
    except ValueError as exc:
        detail = (
            "Use a non-empty Named List name without surrounding spaces or repeated @."
            if persisted and list_type == "sql_fixed"
            else str(exc)
        )
        raise HTTPException(status_code=422, detail=detail) from exc


def _canonical_ns_identity(name: str) -> str:
    """Return the canonical lowercase, unprefixed identity for namespace checks.

    Bug-7944/Bug-7961/Bug-7928: parameters are stored as ``@name``, named lists
    as ``name`` — strip the leading ``@`` and lowercase so both resolve to the
    same identity for collision detection.
    """
    stripped = name.lstrip("@") if name.startswith("@") else name
    return stripped.lower()


async def _named_set_holding_reference(
    db, model_id: UUID, name: str, *, exclude_id: UUID | None = None,
) -> str | None:
    """The stored name of another set that a deployment resolves to the same reference.

    Deployed lookup keys every set of a model, SQL or MDX, by its reference
    name, so ``Board`` and ``@Board`` cannot both exist (Bug-18455).
    """
    query = select(NamedSet.name).where(
        NamedSet.model_id == model_id,
        sa_func.lower(NamedSet.name).in_(reference_spellings(name)),
    )
    if exclude_id is not None:
        query = query.where(NamedSet.id != exclude_id)
    return (await db.execute(query.limit(1))).scalar_one_or_none()


async def _assert_named_set_name_available(
    db, model_id: UUID, name: str, *, exclude_id: UUID | None = None,
) -> None:
    held = await _named_set_holding_reference(db, model_id, name, exclude_id=exclude_id)
    if held is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"The name '{name}' is not available: a named set called '{held}' already "
                f"exists in this model. Letter case and a leading @ do not make a name different."
            ),
        )


async def _check_parameter_namespace_collision(
    db,
    model_id: UUID,
    name: str,
) -> None:
    """Reject if a ModelParameter with the same canonical name exists.

    Named lists and model parameters share the ``@`` namespace. A collision
    at query time would be ambiguous (see spec section 5.2).

    Bug-7944: uses the canonical identity function so ``@Region`` parameter
    collides with ``region`` named list.
    """
    canonical = _canonical_ns_identity(name)
    # DB-side filter: parameters store names as @Name, so strip the leading
    # @ and lowercase for comparison. sa_func.ltrim + sa_func.lower.
    result = await db.execute(
        select(ModelParameter.id, ModelParameter.name).where(
            ModelParameter.model_id == model_id,
            sa_func.lower(
                sa_func.ltrim(ModelParameter.name, "@")
            ) == canonical,
        ).limit(1)
    )
    row = result.first()
    if row is not None:
        _, param_name = row
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"A model parameter called '{param_name}' already exists in this model. "
                f"Named lists and parameters share the @ namespace and must have "
                f"unique names (case-insensitive)."
            ),
        )
    # Bug-9496: also check against Named Queries.
    nq_result = await db.execute(
        select(NamedQuery.id, NamedQuery.name).where(
            NamedQuery.model_id == model_id,
            sa_func.lower(NamedQuery.name).in_(reference_spellings(name)),
        ).limit(1)
    )
    nq_row = nq_result.first()
    if nq_row is not None:
        _, nq_name = nq_row
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"A Named Query called '{nq_name}' already exists in this model. "
                f"Named lists, parameters and Named Queries share the @ namespace "
                f"and must have unique names (case-insensitive)."
            ),
        )


# Bug-9877 (audit rows A18/A19/A20/A39): named-set persona visibility is no
# longer a bracket-token regex over the stored MDX. It is an attempted BIND of
# the set's definition over the persona's model query, performed by
# ``src.api.named_set_visibility`` through the query-router's own persona path.
# The old scan compared dimension names only, never looked at the ranking or
# filter MEASURE inside ``TopCount(...)`` / ``Filter(...)``, and left any token
# it could not resolve VISIBLE. See the module docstring for the call site.


def _named_sets_by_name(named_sets: list[NamedSet]) -> dict[str, NamedSet]:
    """Resolve references in the same order as the XMLA inliner."""
    by_name: dict[str, NamedSet] = {}
    for ns in named_sets:
        by_name.setdefault(ns.name.lower(), ns)
    return by_name


def _named_set_dependencies(expression: str) -> set[str]:
    try:
        return named_set_dependency_names(expression)
    except named_set_visibility.MDXParserUnavailableError as exc:
        raise HTTPException(status_code=503, detail="Governed compatibility unavailable") from exc


async def _persona_visible_named_sets(
    db,
    named_sets: list[NamedSet],
    *,
    model: Model,
    persona: Any | None,
    bearer: str,
    query_scope: dict | None = None,
    authoring: bool = False,
    surface: NamedSetSurface | None = None,
    definitions: list[NamedSet] | None = None,
    allow_draft_dependencies: bool = False,
    discovery_hierarchies: dict[UUID, list[str]] | None = None,
    expected_deployed_version_id: str | None = None,
    reference_names: list[str] | None = None,
    sql_catalogue: bool = False,
    reference_deadline: float | None = None,
    reference_tenant_id: str | None = None,
) -> tuple[list[NamedSet], list[NamedSet]]:
    """Split *named_sets* into (visible, hidden) for the effective persona.

    Visible iff the set's definition binds over the persona model query. The
    model surface is loaded once for the whole list (the N+1 guard Bug-7255
    added for the previous scan).
    """
    deployed_version_id = expected_deployed_version_id or (
        str(model.deployed_version_id) if surface is not None and model.deployed_version_id else None
    )
    reference_lookup = reference_names is not None and deployed_version_id is not None
    # Model Builder authoring keeps the modeller's own authorization: the
    # persona a modeller queries with is not a consumer visibility boundary.
    if not reference_lookup and (not named_sets or authoring):
        return list(named_sets), []
    if surface is None and named_sets:
        surface = await ModelSurface.load(db, model.id)
    if definitions is None:
        definitions = named_sets
        if any(
            ns.list_type != "sql_fixed" and _named_set_dependencies(ns.expression or "")
            for ns in named_sets
        ):
            query = select(NamedSet).where(NamedSet.model_id == model.id)
            if not deployed_version_id and not allow_draft_dependencies:
                query = query.where(NamedSet.certification_status != "draft")
            query = query.order_by(NamedSet.name)
            result = await db.execute(query)
            definitions = list(result.scalars().all())
            if deployed_version_id:
                if str(model.deployed_version_id) != deployed_version_id:
                    raise HTTPException(status_code=409, detail=NAMED_SET_DEPLOYMENT_CONFLICT_DETAIL)
                try:
                    resolved, _ = await resolve_served_named_sets(
                        db, model, definitions, allow_draft=allow_draft_dependencies,
                    )
                except NamedSetSnapshotInvalidError as exc:
                    raise HTTPException(
                        status_code=409,
                        detail=f"{NamedSetSnapshotInvalidError.error_code}: {exc}",
                    ) from exc
                definitions = [row.named_set for row in resolved]

    canonical = _canonical_ns_identity if sql_catalogue else str.lower
    requested = {canonical(name) for name in reference_names} if reference_lookup else set()
    by_name = _named_sets_by_name(definitions)
    verdicts: dict[UUID | None, bool] = {}
    persona_relations = None
    expansion_inputs = None

    async def binding_definition(
        ns: NamedSet, deadline: float | None = None, worker: PreparationWorker | None = None,
    ) -> tuple[str | None, str | None, set[str]] | None:
        nonlocal persona_relations, expansion_inputs
        expanded_expression = None
        dependencies: set[str] = set()
        if ns.list_type != "sql_fixed":
            if deadline is None:
                expanded = expand_named_set_expression(ns, by_name)
            else:
                if expansion_inputs is None:
                    # Send only the attributes expansion reads. The worker
                    # has no use for saved SQL, member lists or ORM state.
                    expansion_inputs = {
                        name: SimpleNamespace(
                            name=row.name, expression=row.expression, list_type=row.list_type,
                            certification_status=row.certification_status,
                        )
                        for name, row in by_name.items()
                    }
                expanded = await _run_named_set_preparation(
                    worker, deadline, expand_named_set_expression, expansion_inputs[ns.name.lower()],
                    expansion_inputs, deadline=deadline,
                )
            if expanded is None:
                return None
            expression, dependencies = expanded
            if dependencies:
                expanded_expression = expression

        saved_sql = None
        definition = ns.builder_definition if isinstance(ns.builder_definition, dict) else {}
        builder_type = definition.get("type")
        if deployed_version_id and (
            builder_type == "sql_query"
            or (ns.list_type == "sql_fixed" and builder_type in _DYNAMIC_BUILDER_TYPES)
        ):
            recorded = recorded_list_query(definition, definition.get("refresh_context"))
            if recorded is None:
                return None
            if reference_tenant_id is not None and reference_lookup:
                # A cancelled metadata read must leave sibling proofs and the
                # request's deployment check with usable transactions.
                try:
                    async with aclosing(get_tenant_db(reference_tenant_id)) as sessions:
                        probe_db = await anext(sessions)
                        relations = await saved_query_persona_relations(model.id, model.slug, probe_db)
                except SQLAlchemyError:
                    log.warning("Could not resolve persona relations for model %s", model.id, exc_info=True)
                    return None
                saved_sql = await _run_named_set_preparation(
                    worker, deadline,
                    saved_query_over_model, recorded, model.slug, persona_relation_names=relations,
                )
            else:
                try:
                    if persona_relations is None:
                        persona_relations = await saved_query_persona_relations(model.id, model.slug, db)
                except SQLAlchemyError as exc:
                    raise HTTPException(status_code=503, detail="Governed compatibility unavailable") from exc
                saved_sql = saved_query_over_model(recorded, model.slug, persona_relation_names=persona_relations)
        return expanded_expression, saved_sql, dependencies

    async def binds(ns: NamedSet) -> bool:
        key = ns.id
        if key in verdicts:
            return verdicts[key]
        prepared = await binding_definition(ns)
        if prepared is None:
            verdicts[key] = False
            return False
        expanded_expression, saved_sql, dependencies = prepared
        # A parent cannot publish a dependency that Execute would withhold.
        for name in sorted(dependencies):
            if not await binds(by_name[name]):
                verdicts[key] = False
                return False
        resolved_hierarchies = [] if discovery_hierarchies is not None and expanded_expression is not None else None
        verdict = await named_set_binds_for_persona(
            ns,
            model_id=model.id,
            model_slug=model.slug,
            surface=surface,
            persona=persona,
            bearer=bearer,
            **({"expanded_expression": expanded_expression} if expanded_expression is not None else {}),
            **({"resolved_hierarchies": resolved_hierarchies} if resolved_hierarchies is not None else {}),
            **({"expected_deployed_version_id": str(deployed_version_id)} if deployed_version_id else {}),
            **({"query_scope": query_scope} if query_scope else {}),
            **({"saved_sql": saved_sql} if saved_sql is not None else {}),
        )
        if verdict and discovery_hierarchies is not None and resolved_hierarchies is not None and key is not None:
            discovery_hierarchies[key] = resolved_hierarchies
        verdicts[key] = verdict
        return verdict

    if reference_lookup:
        return await _bind_named_set_references(
            requested, canonical=canonical, by_name=by_name,
            binding_definition=binding_definition, surface=surface,
            model=model, persona=persona, bearer=bearer, query_scope=query_scope,
            deployed_version_id=deployed_version_id, deadline=reference_deadline,
        )

    visible: list[NamedSet] = []
    hidden: list[NamedSet] = []
    for ns in named_sets:
        try:
            verdict = await binds(ns)
        except named_set_visibility.MDXParserUnavailableError as exc:
            raise HTTPException(status_code=503, detail="Governed compatibility unavailable") from exc
        (visible if verdict else hidden).append(ns)
    return visible, hidden


_Prepared = TypeVar("_Prepared")


async def _run_named_set_preparation(
    worker: PreparationWorker | None, until: float | None, prepare: Callable[..., _Prepared], /, *args, **kwargs,
) -> _Prepared:
    if worker is None:
        return prepare(*args, **kwargs)
    return await worker.run(until, prepare, *args, **kwargs)


async def _bind_named_set_references(
    requested: set[str], *,
    canonical: Callable[[str], str],
    by_name: dict[str, NamedSet],
    binding_definition: Callable[
        [NamedSet, float | None, PreparationWorker | None],
        Awaitable[tuple[str | None, str | None, set[str]] | None],
    ],
    surface: NamedSetSurface | None,
    model: Model,
    persona: Any | None,
    bearer: str,
    query_scope: dict | None,
    deployed_version_id: str,
    deadline: float | None,
) -> tuple[list[NamedSet], list[NamedSet]]:
    if not requested or surface is None:
        return [], []
    try:
        async with deadline_timeout(deadline):
            await release_task_sessions()
    except TimeoutError as exc:
        raise HTTPException(status_code=503, detail="Governed compatibility unavailable") from exc
    available = max(0.0, deadline - time.time()) if deadline is not None else 0.0
    if deadline is not None and available == 0:
        raise HTTPException(status_code=503, detail="Governed compatibility unavailable")
    # Queueing and both launches share one admission window before any
    # name-dependent lookup. A queued request must not discard a healthy
    # child just because capacity became available near the retry boundary.
    single_reference = len(requested) == 1

    async def start_worker(admission_end: float) -> PreparationWorker | None:
        if admission_end > time.time():
            try:
                return await start_preparation_worker(
                    admission_end, launch_limit=None if single_reference else available / 4,
                )
            except BrokenWorkerProcess:
                log.warning("Named-set preparation worker failed for model %s", model.id, exc_info=True)
            except TimeoutError:
                pass
        return None

    async def recover(
        worker: PreparationWorker, broken: bool, recovery_budget: float,
    ) -> PreparationWorker | None:
        # The worker stops an overrunning preparation itself, so recovery
        # normally only collects that reply within a short bounded grace window.
        # If the child does not settle in time or broke, kill, reap and replace
        # it under the held capacity token with its own replacement deadline.
        if recovery_budget <= 0:
            worker.close()
            return None
        settle_seconds = 0.0 if broken else min(0.25, recovery_budget * 0.2)
        replacement_seconds = recovery_budget - settle_seconds
        try:
            if not broken:
                settle_end = min(time.time() + settle_seconds, deadline)
                if settle_end > time.time() and await worker.settle(settle_end):
                    return worker
            replacement_end = min(time.time() + replacement_seconds, deadline)
            if replacement_end > time.time():
                await worker.start(replacement_end)
                return worker
        except BrokenWorkerProcess:
            log.warning("Named-set preparation worker failed for model %s", model.id, exc_info=True)
        except TimeoutError:
            pass
        worker.close()
        return None

    async def prepare_probes(
        name: str, worker: PreparationWorker | None, preparation_end: float | None,
    ) -> dict[str, str]:
        probes: dict[str, str] = {}
        pending = [name]
        queued = {name}
        async with deadline_timeout(preparation_end):
            while pending:
                current = pending.pop()
                ns = by_name[current]
                prepared = await binding_definition(ns, preparation_end, worker)
                if prepared is None:
                    return {}
                expanded_expression, saved_sql, children = prepared
                definition = SimpleNamespace(
                    id=ns.id, name=ns.name, list_type=ns.list_type, expression=ns.expression,
                    dimensions=ns.dimensions, builder_definition=ns.builder_definition,
                )
                probe = await _run_named_set_preparation(
                    worker, preparation_end, prepare_named_set_probe, definition, model_slug=model.slug, surface=surface,
                    expanded_expression=expanded_expression, saved_sql=saved_sql,
                )
                if probe is None:
                    return {}
                probes[current] = probe[0]
                additional = children - queued
                pending.extend(sorted(additional, reverse=True))
                queued.update(additional)
        return probes

    async def bind_probes(probes: dict[str, str], slot_end: float | None) -> set[str]:
        if not probes:
            return set()
        async with deadline_timeout(slot_end):
            bound = await named_set_visibility.probe_binds_batch(
                model_id=model.id, statements=list(probes.values()),
                persona_id=str(persona.id) if persona else None, bearer=bearer,
                deadline=slot_end,
                expected_deployed_version_id=deployed_version_id,
                withhold_unavailable_statements=True,
                **{k: v for k, v in (query_scope or {}).items() if not k.startswith("_") and v},
            )
        # The full dependency closure must bind for this root to serve.
        return set(probes) if all(bound) and len(bound) == len(probes) else set()

    visible: set[str] = set()
    hidden = []
    worker = None
    try:
        per_ref_seconds = 0.0
        if deadline is not None:
            # Admission precedes every name-dependent step, so whether a
            # submitted name exists never decides if this request gets a worker.
            admission_end = (
                binding_deadline(available, binding_deadline(available, deadline))
                if single_reference else deadline - available / 2
            )
            worker = await start_worker(admission_end)
            if worker is None and not single_reference:
                worker = await start_worker(admission_end)
            if worker is None:
                raise HTTPException(status_code=503, detail="Governed compatibility unavailable")
            remaining = max(0.0, deadline - time.time())
            if remaining == 0:
                raise HTTPException(status_code=503, detail="Governed compatibility unavailable")
            per_ref_seconds = remaining / len(requested)
        roots: dict[str, list[str]] = {}
        for name, ns in by_name.items():
            key = canonical(ns.name)
            if ns.list_type != "sql_fixed" and key in requested:
                roots.setdefault(key, []).append(name)
        pending_recovery: tuple[bool, float] | None = None
        for names in roots.values():
            if deadline is not None:
                item_seconds = per_ref_seconds / len(names)
                item_recovery = 0.0 if (single_reference and len(names) == 1) else item_seconds / 2
                item_proof = item_seconds - item_recovery
            else:
                item_recovery = 0.0
                item_proof = 0.0
            for name in names:
                if deadline is not None:
                    if pending_recovery is not None:
                        was_broken, recovery_budget = pending_recovery
                        pending_recovery = None
                        worker = await recover(worker, was_broken, recovery_budget)
                        if worker is None:
                            raise HTTPException(
                                status_code=503, detail="Governed compatibility unavailable",
                            )
                    now = time.time()
                    if now >= deadline:
                        raise HTTPException(
                            status_code=503, detail="Governed compatibility unavailable",
                        )
                    slot_end = (
                        deadline if (single_reference and len(names) == 1)
                        else min(now + item_proof, deadline)
                    )
                else:
                    slot_end = None
                try:
                    preparation_end = binding_deadline(item_proof, slot_end) if slot_end is not None else None
                    probes = await prepare_probes(name, worker, preparation_end)
                except (TimeoutError, BrokenWorkerProcess) as exc:
                    broken = isinstance(exc, BrokenWorkerProcess)
                    if broken:
                        log.warning("Named-set preparation worker failed for model %s", model.id, exc_info=True)
                    if worker is not None:
                        pending_recovery = (broken, item_recovery)
                    hidden.append(name)
                    continue
                except named_set_visibility.MDXParserUnavailableError:
                    hidden.append(name)
                    continue
                try:
                    admitted = await bind_probes(probes, slot_end)
                except TimeoutError:
                    admitted = set()
                if admitted:
                    visible.update(admitted)
                else:
                    hidden.append(name)
    finally:
        if worker is not None:
            worker.close()
    return (
        [ns for name, ns in by_name.items() if name in visible],
        [by_name[name] for name in hidden if name not in visible],
    )


def _check_named_set_catalogue_version(model: Model, query_scope: dict | None) -> None:
    if query_scope and str(model.deployed_version_id) != query_scope["_field_surface"]["deployed_version_id"]:
        raise HTTPException(status_code=409, detail=NAMED_SET_DEPLOYMENT_CONFLICT_DETAIL)


async def _named_set_request_persona(db, model, current_user, persona_id, query_scope):
    if query_scope:
        selected = query_scope["_field_surface"]["persona_id"]
        return SimpleNamespace(id=selected) if selected else None
    return await resolve_effective_persona(
        db, current_user=current_user, model_id=model.id, requested_persona_id=persona_id,
    )


async def _load_visible_named_set(
    db, model: Model, named_set_id: UUID, current_user: CurrentUser, *,
    persona_id: UUID | None, query_scope: dict | None, deployed_only: bool = False,
) -> tuple[NamedSet, ResolvedNamedSet | None, Any, bool]:
    _check_named_set_catalogue_version(model, query_scope)
    is_modeler = await caller_has_role(db, current_user, model.project_id, "modeler", model.id)
    authoring = is_modeler and draft_catalogue_requested(
        current_user, persona_id=persona_id, deployed_only=deployed_only, query_scope=query_scope,
    )
    if authoring:
        ns = await load_scoped_record(db, NamedSet, named_set_id, model_id=model.id)
        if ns is not None:
            return ns, None, None, is_modeler
    else:
        persona = await _named_set_request_persona(db, model, current_user, persona_id, query_scope)
        visible, deployed = await _read_named_set_catalogue(
            db, model, persona=persona, bearer=forward_user_token(current_user),
            query_scope=query_scope, authoring=authoring, allow_draft=is_modeler,
            named_set_id=named_set_id,
        )
        # Resolve the ID only after the catalogue has an authoritative verdict.
        # Looking up an individual set first makes an outage reveal its existence.
        for ns in visible:
            if ns.id == named_set_id:
                return ns, deployed.get(ns.id), persona, is_modeler
    raise HTTPException(status_code=404, detail="Named set not found")


async def _read_named_set_catalogue(
    db, model: Model, *, persona: Any | None, bearer: str, query_scope: dict | None,
    authoring: bool, allow_draft: bool, sql_catalogue: bool = False,
    exclude_deprecated: bool = False,
    discovery_hierarchies: dict[UUID, list[str]] | None = None,
    reference_names: list[str] | None = None,
    reference_deadline: float | None = None,
    reference_tenant_id: str | None = None,
    named_set_id: UUID | None = None,
) -> tuple[list[NamedSet], dict[UUID, ResolvedNamedSet]]:
    """The lists this caller may see. ``named_set_id`` asks for one of them:
    when it is visible, it is returned alone and no other list is checked."""
    result = await db.execute(
        select(NamedSet).where(NamedSet.model_id == model.id).order_by(NamedSet.name)
    )
    definitions = list(result.scalars().all())
    deployed: dict[UUID, ResolvedNamedSet] = {}
    surface = None
    if not authoring:
        try:
            resolved, withheld = await resolve_served_named_sets(
                db, model, definitions, allow_draft=allow_draft,
            )
        except NamedSetSnapshotInvalidError as exc:
            raise HTTPException(
                status_code=409,
                detail=f"{NamedSetSnapshotInvalidError.error_code}: {exc}",
            ) from exc
        if withheld:
            log.info(
                "Named sets withheld from BI for model %s: %s not present in "
                "deployed version %s.",
                model.id, [str(value) for value in withheld], model.deployed_version_id,
            )
        deployed = {row.named_set.id: row for row in resolved}
        definitions = [row.named_set for row in resolved]
        if resolved:
            surface = resolved[0].surface

    if exclude_deprecated:
        definitions = [ns for ns in definitions if ns.certification_status != "deprecated"]
    candidates = [ns for ns in definitions if ns.list_type != "sql_fixed"] if sql_catalogue else definitions
    check = partial(
        _persona_visible_named_sets, db, model=model, surface=surface, definitions=definitions,
        persona=persona, bearer=bearer, authoring=authoring, query_scope=query_scope,
        discovery_hierarchies=discovery_hierarchies,
        expected_deployed_version_id=(
            str(model.deployed_version_id) if not authoring and model.deployed_version_id else None
        ),
        reference_names=reference_names, sql_catalogue=sql_catalogue,
        reference_deadline=reference_deadline,
        reference_tenant_id=reference_tenant_id,
    )
    wanted = [ns for ns in candidates if named_set_id is not None and ns.id == named_set_id]
    if wanted:
        visible, _ = await check(wanted)
        if visible:
            return visible, deployed
    # A hidden and an unknown list both end here, so an outage answers them alike.
    visible, hidden = await check(candidates)
    if hidden:
        log.info(
            "Named sets hidden from persona %s on model %s: %s do not bind "
            "over the persona model query.",
            getattr(persona, "id", None), model.id, [str(ns.id) for ns in hidden],
        )
    return visible, deployed


async def _admit_named_set_usage(
    db, model: Model, named_set_id: UUID, current_user: CurrentUser, *,
    persona_id: UUID | None, query_scope: dict | None,
) -> None:
    """Admit a usage report or listing for *named_set_id*, or raise 404.

    Usage telemetry is a modeller authoring action: a modeller keeps modeller
    authorization. Anyone else is admitted only for a set the consumer
    catalogue serves over their persona and working scope.
    """
    if await caller_has_role(db, current_user, model.project_id, "modeler", model.id):
        ns = await load_scoped_record(db, NamedSet, named_set_id, model_id=model.id)
        if ns is None:
            raise HTTPException(status_code=404, detail="Named set not found")
        return
    await _load_visible_named_set(
        db, model, named_set_id, current_user, persona_id=persona_id, query_scope=query_scope,
    )


def _referenced_named_set_closure(
    named_sets: list[NamedSet], reference_names: list[str],
) -> list[NamedSet]:
    """Select requested sets and dependencies in the admitted catalogue."""
    requested = {value.strip().lower() for value in reference_names if value.strip()}
    by_name = _named_sets_by_name(named_sets)
    dependencies = {
        name: _named_set_dependencies(ns.expression or "") & by_name.keys()
        for name, ns in by_name.items() if ns.list_type != "sql_fixed"
    }
    selected = requested & by_name.keys()
    pending = list(selected)
    while pending:
        additional = dependencies.get(pending.pop(), set()) - selected
        selected.update(additional)
        pending.extend(additional)
    return [ns for ns in named_sets if ns.name.lower() in selected]


_require_named_set_viewer = require_role("viewer").dependency
_require_named_set_query_viewer = require_role("viewer", embed_capability="query").dependency


async def _named_set_catalogue_access(
    request: Request,
    project_id: UUID,
    sql_catalogue: bool = False,
    current_user: CurrentUser = Depends(get_current_user),
) -> None:
    if not sql_catalogue:
        await _require_named_set_viewer(request, project_id, current_user)
        return
    marker = request.headers.get(INTERNAL_BYPASS_HEADER, "")
    if not marker.isascii() or not is_internal_request_header(marker):
        raise HTTPException(status_code=403, detail="Internal catalogue access required")
    await _require_named_set_query_viewer(request, project_id, current_user)


@router.get("", response_model=list[NamedSetResponse])
async def list_named_sets(
    project_id: UUID,
    model_id: UUID,
    response: Response,
    request: Request,
    persona_id: UUID | None = Query(default=None),
    reference_name: list[str] | None = Query(
        default=None,
        description=(
            "Optional exact saved-set names referenced by an Execute request. "
            "Limits the output of the governed catalogue to referenced sets "
            "and their saved-set dependencies."
        ),
    ),
    deployed_only: bool = Query(
        default=False,
        description=(
            "Read definitions from the deployed model snapshot. Viewer and scoped "
            "requests use the deployed snapshot by default. Unscoped Model Builder "
            "requests from modellers can read drafts."
        ),
    ),
    current_user: CurrentUser = Depends(get_current_user),
    _: None = Depends(_named_set_catalogue_access),
    query_scope: Annotated[dict | None, Depends(requested_query_scope)] = None,
    sql_catalogue: bool = False,
) -> list[NamedSetResponse]:
    reference_deadline = None
    authority_deadline = None
    if reference_name is not None:
        if not sql_catalogue:
            # The binding endpoint requires query access. Check it before
            # matching any names, including for explore-only embed readers.
            await require_capability("query")(current_user)
        timeout = float(system_snapshot_get("gateway.router_client_timeout_default"))
        authority_deadline = binding_deadline(
            timeout,
            received_deadline(request.headers.get(NAMED_SET_DEADLINE_HEADER)),
        )
        # Leave time for the final version check as well as the HTTP reply.
        reference_deadline = binding_deadline(timeout, authority_deadline)
    async for db in get_tenant_db(current_user.tenant_id):
        # F-018-04: verify the model belongs to the project in the path.
        model = await ensure_model_in_project(
            db, project_id=project_id, model_id=model_id,
        )
        if sql_catalogue and not query_scope:
            raise HTTPException(status_code=422, detail="SQL catalogue needs a deployed field surface")
        _check_named_set_catalogue_version(model, query_scope)
        source_system = None if sql_catalogue else await _model_source_system(db, model_id)
        is_modeler = await caller_has_role(db, current_user, project_id, "modeler", model_id)
        authoring = is_modeler and draft_catalogue_requested(
            current_user, persona_id=persona_id, deployed_only=deployed_only or sql_catalogue,
            query_scope=query_scope,
        )
        if reference_deadline is not None and not authoring and not query_scope and model.deployed_version_id:
            # Scoped calls already obtained this proof in requested_query_scope.
            # An unscoped lookup must establish the same authority before it
            # reads the named-set namespace, even when no requested name exists.
            version_id = str(model.deployed_version_id)
            try:
                async with deadline_timeout(reference_deadline):
                    await release_task_sessions()
                    surface = require_target_surface(await bound_field_surface(
                        str(model.id), current_user,
                        persona_id=str(persona_id) if persona_id else None,
                        expected_deployed_version_id=version_id,
                    ), model_id=str(model.id), version_id=version_id)
            except TimeoutError as exc:
                raise HTTPException(status_code=503, detail="Governed field surface unavailable") from exc
            query_scope = {"_field_surface": surface, "fact_group_id": surface["fact_group_id"]}
        persona = None if authoring else await _named_set_request_persona(
            db, model, current_user, persona_id, query_scope,
        )
        internal = is_internal_request_header(request.headers.get(INTERNAL_BYPASS_HEADER))
        discovery_hierarchies = {} if internal and deployed_only and reference_name is None else None
        deploy_epoch = model.deploy_epoch if authority_deadline is not None and query_scope else None
        visible, _ = await _read_named_set_catalogue(
            db, model, persona=persona, bearer=forward_user_token(current_user),
            query_scope=query_scope, authoring=authoring, allow_draft=is_modeler,
            sql_catalogue=sql_catalogue,
            # Preserve published certification for the API. MDX discovery
            # and reference expansion share the BI gateway's retired-set rule.
            exclude_deprecated=internal and deployed_only and not sql_catalogue,
            discovery_hierarchies=discovery_hierarchies,
            reference_names=reference_name, reference_deadline=reference_deadline,
            reference_tenant_id=current_user.tenant_id,
        )
        if authority_deadline is not None and query_scope:
            # The final authority check is request-wide. Individual probes
            # reject stale versions, but only this check can report a conflict
            # for both an empty lookup and one that had definitions to bind.
            try:
                async with deadline_timeout(authority_deadline):
                    # A cancelled preparation may have interrupted the original
                    # session. Read current authority independently of it.
                    async with aclosing(get_tenant_db(current_user.tenant_id)) as sessions:
                        current_db = await anext(sessions)
                        current_model = await current_db.get(Model, model_id, populate_existing=True)
            except (SQLAlchemyError, TimeoutError) as exc:
                raise HTTPException(status_code=503, detail="Governed field surface unavailable") from exc
            if current_model is None or current_model.deploy_epoch != deploy_epoch:
                raise HTTPException(status_code=409, detail=NAMED_SET_DEPLOYMENT_CONFLICT_DETAIL)
            _check_named_set_catalogue_version(current_model, query_scope)
        if authoring and reference_name is not None:
            visible = _referenced_named_set_closure(visible, reference_name)
        # Bug-7949: expose the effective member cap to the frontend via a
        # response header, so it doesn't need to hardcode 1000.
        member_cap = min(
            _settings.NAMED_LIST_MEMBER_CAP,
            _settings.NAMED_LIST_MEMBER_CAP_CEILING,
        )
        response.headers["X-Named-List-Member-Cap"] = str(member_cap)
        if sql_catalogue:
            return [_named_set_identity_response(ns) for ns in visible]
        rows = [
            _decorate_named_set_response(
                ns, source_system,
                include_saved_query=internal and deployed_only and reference_name is not None,
            )
            for ns in visible
        ]
        if authoring:
            await _attach_published_certification(db, model, visible, rows)
        if discovery_hierarchies:
            for row in rows:
                row.resolved_mdx_hierarchies = discovery_hierarchies.get(row.id)
        return rows
    return []


@router.get("/{named_set_id}", response_model=NamedSetResponse)
async def get_named_set(
    project_id: UUID,
    model_id: UUID,
    named_set_id: UUID,
    request: Request,
    persona_id: UUID | None = Query(default=None),
    current_user: CurrentUser = Depends(get_current_user),
    _: None = require_role("viewer"),
    query_scope: Annotated[dict | None, Depends(requested_query_scope)] = None,
) -> NamedSetResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        model = await ensure_model_in_project(
            db, project_id=project_id, model_id=model_id,
        )
        ns, served, *_ = await _load_visible_named_set(
            db, model, named_set_id, current_user, persona_id=persona_id, query_scope=query_scope,
        )

        response = _decorate_named_set_response(
            ns, await _model_source_system(db, model_id),
        )
        if served is None:
            await _attach_published_certification(db, model, [ns], [response])
        return response
    raise HTTPException(status_code=500, detail="DB session exhausted")


@router.post(
    "",
    response_model=NamedSetResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[require_role("modeler")],
)
async def create_named_set(
    project_id: UUID,
    model_id: UUID,
    body: NamedSetCreate,
    current_user: CurrentUser = Depends(get_current_user),
) -> NamedSetResponse:
    data = body.model_dump()

    # A list of a structured kind is saved with its definition; the rule and
    # its message live in shared.named_list_compiler.
    missing = missing_definition_error(
        data.get("name"), data.get("list_type"), data.get("builder_definition"),
    )
    if missing:
        raise HTTPException(status_code=422, detail=missing)

    # Bug-10210: a body with neither an expression nor a builder definition is
    # malformed whatever the model holds; reject it before any database work
    # (compilation itself needs model metadata and runs after the lock).
    if (
        data.get("list_type") != "sql_fixed"
        and not data.get("builder_definition")
        and not data.get("expression")
    ):
        raise HTTPException(
            status_code=422,
            detail="Either 'expression' or a valid 'builder_definition' is required",
        )

    _validate_reference_name(data["name"], data.get("list_type"))
    if data.get("list_type") == "sql_fixed":
        member_cap = min(
            _settings.NAMED_LIST_MEMBER_CAP,
            _settings.NAMED_LIST_MEMBER_CAP_CEILING,
        )
        _validate_sql_fixed_builder(
            data.get("builder_definition"),
            member_cap=member_cap,
        )

    async for db in get_tenant_db(current_user.tenant_id):
        model = await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        # Bug-7982: serialise definition/governance writes against Save/revert.
        await acquire_model_definition_lock(db, model_id)
        await _require_callers_model(db, model, current_user, data)

        # Bug-7250: resolve model metadata BEFORE auto_compile so the compiler
        # can validate dimension/measure references instead of receiving None.
        # Only a builder definition is compiled (sql_fixed never is), so the
        # metadata is loaded only when it will be used.
        needs_compile = (
            data.get("list_type") != "sql_fixed"
            and bool(data.get("builder_definition"))
        )
        model_metadata = (
            await _get_model_metadata(db, model_id) if needs_compile else None
        )
        data = _auto_compile(data, model_metadata)
        # Every calculated list, SQL or Excel, carries its saved query.
        data["builder_definition"] = await _save_calculated_definition(
            data.get("builder_definition"), model_id, db,
        )

        await _assert_named_set_name_available(db, model_id, data["name"])

        # Cross-namespace uniqueness: named lists and model parameters
        # share the @ namespace (spec section 5.2).
        if data.get("list_type") == "sql_fixed":
            await _check_parameter_namespace_collision(db, model_id, data["name"])

        ns = NamedSet(model_id=model_id, **data)
        db.add(ns)
        try:
            await db.flush()
            await _create_version(db, ns, current_user.email, "Created")
            await db.commit()
        except IntegrityError:
            # F-018-19: `UniqueConstraint(model_id, name)` collision — surface a
            # 409 with a clear message instead of leaking a raw 500.
            await db.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"A named set called '{data.get('name')}' already exists in this model.",
            )
        await db.refresh(ns)
        return _decorate_named_set_response(
            ns, await _model_source_system(db, model_id),
            include_saved_query=True,
        )
    raise HTTPException(status_code=500, detail="DB session exhausted")


_MDX_DEFINITION_FIELDS = {"expression", "builder_definition", "list_type"}
_DEFINITION_FIELDS = {"expression", "builder_definition", "list_type", "name", "display_name", "description", "display_folder", "scope", "dimensions"}

# The named-set name uniqueness constraints: the ORM's exact-case pair and the
# case-insensitive index from migration 0172 (Bug-7927).
_NAMED_SET_NAME_CONSTRAINTS = frozenset({
    "named_sets_model_id_name_key", "uq_named_set_model_lower_name",
})


def _revert_name_conflict_detail(version_number: int, name: str | None) -> str:
    return (
        f"Cannot revert to version {version_number}: the restored name "
        f"'{name}' collides with an existing named set in this model "
        f"(case-insensitive). Rename the other set first, then revert."
    )


def _named_set_version_snapshot(ns: NamedSet) -> dict:
    return {
        **{field: getattr(ns, field) for field in _DEFINITION_FIELDS},
        "certification_status": ns.certification_status,
    }


def _definition_revision(ns: NamedSet) -> str:
    definition = {field: getattr(ns, field) for field in _DEFINITION_FIELDS}
    if authored := _calculated_definition(ns.builder_definition):
        definition["builder_definition"] = authored
    # Replaying the same reviewed definition is safe after a definition undo.
    return sha256(json.dumps(definition, sort_keys=True).encode()).hexdigest()


async def _create_version(
    db, ns: NamedSet, changed_by: str | None, summary: str | None, *,
    explicit_certification: bool = False,
    certification_replay: NamedSetCertificationState | None = None,
) -> int:
    snap = _named_set_version_snapshot(ns)
    if explicit_certification:
        # Save and certification writes hold the same model definition lock.
        latest_saved = (
            select(sa_func.max(ModelVersion.version_number)).where(ModelVersion.model_id == ns.model_id)
        ).scalar_subquery()
        saved_version, deployed_version = (await db.execute(
            select(latest_saved, Model.deployed_version_id).where(Model.id == ns.model_id)
        )).one()
        snap[CERTIFICATION_VERSION_KEY] = saved_version if saved_version is not None else 0
        if deployed_version is not None:
            snap[CERTIFICATION_DEPLOYMENT_KEY] = str(deployed_version)
    if certification_replay is not None:
        snap[CERTIFICATION_REPLAY_KEY] = certification_replay.history_version
        if publication := certification_replay.published:
            snap[PUBLISHED_CERTIFICATION_KEY] = publication.status
            snap[CERTIFICATION_DEPLOYMENT_KEY] = str(publication.version_id)
    # F-018-18: `max(version_number)+1` races between two concurrent updates.
    # The unique constraint `uq_named_set_version_number` makes the collision
    # loud; retry under a savepoint with a freshly recomputed max so the second
    # writer lands on the next free number instead of duplicating one.
    for _attempt in range(5):
        max_ver = await db.scalar(
            select(sa_func.max(NamedSetVersion.version_number))
            .where(NamedSetVersion.named_set_id == ns.id)
        )
        version_number = (max_ver or 0) + 1
        try:
            async with db.begin_nested():
                db.add(NamedSetVersion(
                    named_set_id=ns.id,
                    version_number=version_number,
                    changed_by=changed_by,
                    change_summary=summary,
                    snapshot=snap,
                ))
            return version_number
        except IntegrityError:
            # Another transaction took this version number first — recompute.
            continue
    raise HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail="Could not allocate a version number; please retry.",
    )


async def _published_certification(db, model: Model, ns: NamedSet) -> NamedSetPublishedCertification | None:
    # Read the deployment after taking the model definition lock.
    await db.refresh(model, ["deployed_version_id"])
    try:
        resolved, _ = await resolve_served_named_sets(db, model, [ns], allow_draft=True)
    except NamedSetSnapshotInvalidError as exc:
        raise HTTPException(status_code=409, detail=f"{exc.error_code}: {exc}") from exc
    if not resolved:
        return None
    (publication,) = resolved
    return NamedSetPublishedCertification(
        version_id=publication.deployed_version_id, status=publication.named_set.certification_status,
    )


async def _attach_published_certification(
    db, model: Model, named_sets: list[NamedSet], rows: list[NamedSetResponse],
) -> None:
    if not named_sets or not model.deployed_version_id:
        return
    try:
        resolved, _ = await resolve_served_named_sets(db, model, named_sets, allow_draft=True)
    except NamedSetSnapshotInvalidError as exc:
        # A broken publication must still be repairable from the draft editor.
        log.warning("Cannot read published named-set certification for model %s: %s", model.id, exc)
        return
    published = {entry.named_set.id: entry.named_set.certification_status for entry in resolved}
    for row in rows:
        row.published_certification_status = published.get(row.id)


@router.patch(
    "/{named_set_id}",
    response_model=NamedSetUpdateResponse,
    dependencies=[require_role("modeler")],
)
async def update_named_set(
    project_id: UUID,
    model_id: UUID,
    named_set_id: UUID,
    body: NamedSetUpdate,
    current_user: CurrentUser = Depends(get_current_user),
) -> NamedSetResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        model = await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        # Bug-7982: serialise definition/governance writes against Save/revert.
        await acquire_model_definition_lock(db, model_id)
        ns = await load_scoped_record(db, NamedSet, named_set_id, model_id=model_id)
        if ns is None:
            raise HTTPException(status_code=404, detail="Named set not found")
        updates = body.model_dump(exclude_unset=True)
        updates.pop("certification_replay", None)
        replay = body.certification_replay
        prev_cert_status = ns.certification_status
        certification_before = None

        if replay is not None:
            if not await caller_has_role(db, current_user, project_id, "admin", model_id=model_id):
                raise HTTPException(status_code=403, detail="Only admins can replay certification changes")
            if "certification_status" in updates or (replay.history_version is not None and updates):
                raise HTTPException(status_code=422, detail="Replay published certification separately from definition edits")
            if replay.history_version is None and replay.published is not None:
                raise HTTPException(status_code=409, detail="Named set certification history is out of date")
            if replay.expected_definition_revision != _definition_revision(ns):
                raise HTTPException(status_code=409, detail="Named set definition changed since the certification edit")
            expected = replay.expected_history_version
            if expected is None or not await certification_replay_matches(
                db, ns.id, expected=expected,
                target=replay.history_version if replay.history_version is not None else expected,
            ):
                raise HTTPException(status_code=409, detail="Named set certification history changed since the edit")
            if replay.history_version is not None:
                publication = replay.published
                current = await _published_certification(db, model, ns)
                if getattr(current, "version_id", None) != getattr(publication, "version_id", None):
                    raise HTTPException(status_code=409, detail="Named set publication changed since the edit")
                ns.certification_status = replay.draft_status
                await _create_version(
                    db, ns, current_user.email,
                    f"Restored draft certification: {prev_cert_status} -> {ns.certification_status}",
                    certification_replay=replay,
                )
                await db.commit()
                await db.refresh(ns)
                return _decorate_named_set_response(
                    ns, await _model_source_system(db, model_id), include_saved_query=True,
                )

        if "certification_status" in updates:
            requested = updates["certification_status"]
            # Bug-6264: reject arbitrary strings AND an explicit null —
            # certification_status is a NOT NULL controlled enum. Skipping null
            # would fail open (bypass the privileged-status gate) and hit a
            # NOT NULL 500 on commit; fail closed with 422 instead.
            if requested not in CERTIFICATION_STATUSES:
                raise HTTPException(
                    status_code=422,
                    detail=(
                        "certification_status must be one of: "
                        + ", ".join(CERTIFICATION_STATUSES)
                    ),
                )
            # A status-only draft request is the publication withdrawal action.
            # Authorise it before resolving history or changing either status.
            withdraw_publication = requested == "draft" and updates.keys() == {"certification_status"}
            if withdraw_publication or requested not in ("draft", prev_cert_status):
                if not await caller_has_role(db, current_user, project_id, "admin", model_id=model_id):
                    detail = (
                        "Only admins can withdraw published certification"
                        if requested == "draft"
                        else "Only admins can set certified, shared, or deprecated status"
                    )
                    raise HTTPException(status_code=403, detail=detail)
            else:
                # Definition saves may echo the editor's status. Leave draft
                # demotion to the definition-change logic unless withdrawing.
                del updates["certification_status"]

            if withdraw_publication:
                if prev_cert_status == "draft":
                    # The draft may already have been demoted by a definition edit.
                    publication = await _published_certification(db, model, ns)
                    if publication is not None:
                        prev_cert_status = publication.status
                ns.certification_status = "draft"
                await _create_version(
                    db, ns, current_user.email, f"Certification: {prev_cert_status} -> draft",
                    explicit_certification=True,
                )
                await db.commit()
                await db.refresh(ns)
                return _decorate_named_set_response(
                    ns, await _model_source_system(db, model_id), include_saved_query=True,
                )

            if "certification_status" in updates:
                publication = await _published_certification(db, model, ns)
                previous_event = await db.scalar(named_set_certification_history(ns.id).limit(1))
                certification_before = NamedSetCertificationState(
                    draft_status=prev_cert_status, published=publication,
                    history_version=previous_event.version_number if previous_event else 0,
                )

        # Bug-7930: construct the effective post-update object and run the
        # same complete create-time validation before persisting. This prevents
        # a PATCH that sends partial fields or changes list_type/name from
        # bypassing member/type/namespace checks.
        effective_list_type = updates.get("list_type", ns.list_type)
        effective_name = updates.get("name", ns.name)

        # Bug-7944/Bug-7928 / Bug-10231: the shared @ namespace is checked for
        # the EFFECTIVE identity whenever the set is sql_fixed after the update
        # and either its name changes or it is entering sql_fixed (a type-only
        # conversion used to skip the check).
        entering_sql_fixed = (
            effective_list_type == "sql_fixed" and ns.list_type != "sql_fixed"
        )
        renamed = "name" in updates and updates["name"] != ns.name
        if renamed or entering_sql_fixed:
            _validate_reference_name(effective_name, effective_list_type)
        elif "name" in updates:
            _validate_reference_name(effective_name, effective_list_type, persisted=True)
        if renamed:
            await _assert_named_set_name_available(db, model_id, effective_name, exclude_id=ns.id)
        if effective_list_type == "sql_fixed" and (renamed or entering_sql_fixed):
            await _check_parameter_namespace_collision(db, model_id, effective_name)

        # The list as it will be stored must carry its definition when its
        # kind is a structured one (a PATCH may change the kind, or send an
        # explicit null definition).
        missing = missing_definition_error(
            effective_name,
            effective_list_type,
            updates["builder_definition"]
            if "builder_definition" in updates
            else ns.builder_definition,
        )
        if missing:
            raise HTTPException(status_code=422, detail=missing)
        # A list restored from an old version without its definition is
        # reported in Model Health; this save repairs it.
        was_reported = missing_definition_error(
            ns.name, ns.list_type, ns.builder_definition,
        ) is not None

        effective_bd = updates.get("builder_definition", ns.builder_definition)
        if _MDX_DEFINITION_FIELDS.intersection(updates):
            await _require_callers_model(db, model, current_user, {
                "list_type": effective_list_type, "builder_definition": effective_bd,
                "expression": updates.get("expression") if effective_bd else updates.get("expression", ns.expression),
            }, exclude_id=ns.id)
        if effective_list_type == "sql_fixed":
            member_cap = min(
                _settings.NAMED_LIST_MEMBER_CAP,
                _settings.NAMED_LIST_MEMBER_CAP_CEILING,
            )
            _validate_sql_fixed_builder(effective_bd, member_cap=member_cap)
            updates["expression"] = ""
        elif _MDX_DEFINITION_FIELDS.intersection(updates):
            compiled = _auto_compile(
                {
                    "list_type": effective_list_type,
                    "builder_definition": effective_bd,
                    "expression": (
                        updates.get("expression") if effective_bd
                        else updates.get("expression", ns.expression)
                    ),
                },
                await _get_model_metadata(db, model_id) if effective_bd else None,
            )
            updates["expression"] = compiled["expression"]

        if effective_bd and effective_bd.get("type") in _DYNAMIC_BUILDER_TYPES:
            updates["builder_definition"] = await _save_calculated_definition(
                effective_bd, model_id, db,
                current=ns.builder_definition if effective_list_type == ns.list_type else None,
            )

        # Bug-6262 (F-018-02): detect definition changes by comparing
        # actual values against the current state, not by key presence.
        # The frontend serialises the full form (including unchanged
        # fields) on every save; key-presence detection treats a no-op
        # save as a definition change, silently decertifying certified
        # sets and writing junk version rows.
        changed_def_keys = [
            k for k, v in updates.items()
            if k in _DEFINITION_FIELDS and getattr(ns, k) != v
        ]
        changed_definition = bool(changed_def_keys)
        explicit_certification = "certification_status" in updates
        auto_demoted = (
            replay is None and changed_definition and not explicit_certification
            and prev_cert_status in ("certified", "shared")
        )
        draft_certification_before = None
        if auto_demoted and await caller_has_role(db, current_user, project_id, "admin", model_id=model_id):
            draft_certification_before = prev_cert_status
        definition_replay_status = draft_certification_before
        definition_history_version = None
        if changed_definition and certification_before is not None:
            definition_replay_status = certification_before.draft_status
            # The canvas undoes certification before the definition and redoes
            # it afterwards. Both definition replays use the earlier position.
            definition_history_version = certification_before.history_version
        elif definition_replay_status is not None:
            previous_event = await db.scalar(named_set_certification_history(ns.id).limit(1))
            definition_history_version = previous_event.version_number if previous_event else 0
        previous_revision = _definition_revision(ns) if definition_replay_status is not None else None

        if was_reported:
            # Before the changes are applied, so this statement flushes none
            # of them; the save rule above passed, so the report is closed.
            await reconcile_named_list_definition_alert(
                db, model_id=model_id, named_set_id=ns.id, name=effective_name,
                list_type=effective_list_type,
                builder_definition=updates["builder_definition"]
                if "builder_definition" in updates
                else ns.builder_definition,
            )
        for k, v in updates.items():
            setattr(ns, k, v)

        if replay is not None:
            ns.certification_status = replay.draft_status
        elif auto_demoted:
            ns.certification_status = "draft"

        event_version = None
        if changed_definition or explicit_certification:
            summary = (
                f"Updated: {', '.join(changed_def_keys)}" if changed_definition
                else f"Certification: {prev_cert_status} -> {ns.certification_status}"
            )
            event_version = await _create_version(
                db, ns, current_user.email, summary,
                explicit_certification=explicit_certification,
            )
        elif replay is not None and prev_cert_status != ns.certification_status:
            await _create_version(
                db, ns, current_user.email,
                f"Restored draft certification: {prev_cert_status} -> {ns.certification_status}",
            )

        certification_change = None
        definition_certification_change = None
        if certification_before is not None or definition_replay_status is not None:
            # The version write flushed the draft. Read the stored JSON values
            # while the definition lock still protects the reviewed revision.
            await db.refresh(ns, sorted(_DEFINITION_FIELDS))
            definition_revision = _definition_revision(ns)
        if definition_replay_status is not None:
            definition_certification_change = NamedSetCertificationChange(
                before=NamedSetCertificationState(
                    draft_status=definition_replay_status,
                    expected_history_version=definition_history_version,
                    expected_definition_revision=definition_revision,
                ),
                after=NamedSetCertificationState(
                    draft_status=definition_replay_status if certification_before else ns.certification_status,
                    expected_history_version=definition_history_version,
                    expected_definition_revision=previous_revision,
                ),
            )
        if certification_before is not None:
            publication = certification_before.published
            certification_change = NamedSetCertificationChange(
                before=certification_before.model_copy(update={
                    "expected_history_version": event_version,
                    "expected_definition_revision": definition_revision,
                }),
                after=NamedSetCertificationState(
                    draft_status=ns.certification_status,
                    published=publication.model_copy(update={"status": ns.certification_status}) if publication else None,
                    history_version=event_version,
                    expected_history_version=certification_before.history_version,
                    expected_definition_revision=definition_revision,
                ),
            )

        try:
            await db.commit()
        except IntegrityError:
            # F-018-19: a rename can collide with the (model_id, name) unique
            # constraint just like create — return a 409 instead of a raw 500.
            await db.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"A named set called '{updates.get('name')}' already exists in this model.",
            )
        await db.refresh(ns)
        response = _decorate_named_set_response(
            ns, await _model_source_system(db, model_id),
            include_saved_query=True,
        )
        return NamedSetUpdateResponse(
            **response.model_dump(), certification_change=certification_change,
            draft_certification_before=draft_certification_before,
            definition_certification_change=definition_certification_change,
        )
    raise HTTPException(status_code=500, detail="DB session exhausted")


# The canvas history is session-local. Bound how long an unused undo can be replayed.
_NAMED_SET_UNDO_LIFETIME = timedelta(days=1)


@router.delete(
    "/{named_set_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_model=None,
    responses={200: {"model": NamedSetRecovery}},
    dependencies=[require_role("modeler")],
)
async def delete_named_set(
    project_id: UUID,
    model_id: UUID,
    named_set_id: UUID,
    current_user: CurrentUser = Depends(get_current_user),
    recoverable: bool = False,
) -> Response | None:
    async for db in get_tenant_db(current_user.tenant_id):
        model = await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        # Bug-7982: serialise definition/governance writes against Save/revert.
        await acquire_model_definition_lock(db, model_id)
        await db.refresh(model, ["deployed_version_id"])
        # Usage inserts take a foreign-key key lock. Fence them before reading
        # children, so every report committed before deletion is recoverable.
        ns = await db.scalar(select(NamedSet).where(
            NamedSet.id == named_set_id, NamedSet.model_id == model_id,
        ).with_for_update())
        if ns is None:
            raise HTTPException(status_code=404, detail="Named set not found")
        await record_deleted_named_set_certifications(db, model, [ns])
        if not recoverable:
            await purge_entity_soft_references(db, model_id=model_id, entity_id=named_set_id)
        if missing_definition_error(ns.name, ns.list_type, ns.builder_definition):
            # The list was reported in Model Health; it no longer exists.
            await reconcile_named_list_definition_alert(
                db, model_id=model_id, named_set_id=named_set_id, name=ns.name,
                list_type=None, builder_definition=None,
            )
        await db.execute(sa_delete(NamedSetDeletion).where(
            NamedSetDeletion.model_id == model_id,
            or_(
                NamedSetDeletion.named_set_id == named_set_id,
                NamedSetDeletion.expires_at <= sa_func.now(),
            ),
        ))
        recovery_token = None
        if recoverable:
            recovery_token = uuid4()
            snapshot = {
                **_named_set_version_snapshot(ns),
                "owner_user_id": ns.owner_user_id,
                "created_at": ns.created_at.isoformat(),
            }
            snapshot.update(await capture_related_records(db, ns))
            db.add(NamedSetDeletion(
                token=recovery_token, model_id=model_id, named_set_id=ns.id,
                actor_id=current_user.user_id,
                expires_at=datetime.now(timezone.utc) + _NAMED_SET_UNDO_LIFETIME,
                snapshot=snapshot,
            ))
        response = (
            JSONResponse(NamedSetRecovery(recovery_token=recovery_token).model_dump(mode="json"))
            if recovery_token is not None else None
        )
        await db.delete(ns)
        await db.commit()
        return response


@router.post(
    "/restore-deleted",
    response_model=NamedSetResponse,
    dependencies=[require_role("modeler")],
)
async def restore_deleted_named_set(
    project_id: UUID,
    model_id: UUID,
    body: NamedSetRecovery,
    current_user: CurrentUser = Depends(get_current_user),
) -> NamedSetResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await acquire_model_definition_lock(db, model_id)
        deletion = await db.scalar(select(NamedSetDeletion).where(
            NamedSetDeletion.token == body.recovery_token,
            NamedSetDeletion.model_id == model_id,
            NamedSetDeletion.actor_id == current_user.user_id,
            NamedSetDeletion.expires_at > sa_func.now(),
        ))
        if deletion is None:
            raise HTTPException(status_code=404, detail="Named set recovery snapshot not found")

        data = dict(deletion.snapshot)
        data["created_at"] = datetime.fromisoformat(data["created_at"])
        _validate_reference_name(data.get("name"), data.get("list_type"), persisted=True)
        await _assert_named_set_name_available(db, model_id, data["name"])
        if data["list_type"] == "sql_fixed":
            await _check_parameter_namespace_collision(db, model_id, data["name"])
        elif data["builder_definition"] and data["builder_definition"].get("type") != "sql_query":
            # Restore the server's definition and refresh result together.
            # Recompile legacy structured MDX snapshots using their own rule.
            data.pop("expression")
            _auto_compile(data)
        fields = (*_DEFINITION_FIELDS, "certification_status", "owner_user_id", "created_at")
        ns = NamedSet(
            id=deletion.named_set_id, model_id=model_id,
            **{key: data[key] for key in fields if key in data},
        )
        db.add(ns)
        try:
            await db.flush()
            await restore_related_records(db, ns, data)
            await restore_replacement_links(db, ns, data.get("replacement_links", []))
            if missing_definition_error(ns.name, ns.list_type, ns.builder_definition):
                await reconcile_named_list_definition_alert(
                    db, model_id=model_id, named_set_id=ns.id, name=ns.name,
                    list_type=ns.list_type, builder_definition=ns.builder_definition,
                )
            await _create_version(db, ns, current_user.email, "Restored after deletion")
            await clear_deleted_named_set_certifications(db, model_id, [ns.id])
            await db.delete(deletion)
            await db.commit()
        except IntegrityError:
            await db.rollback()
            raise HTTPException(
                status_code=409, detail="A named set with that identity or name already exists.",
            )
        await db.refresh(ns)
        return _decorate_named_set_response(
            ns, await _model_source_system(db, model_id), include_saved_query=True,
        )
    raise HTTPException(status_code=500, detail="DB session exhausted")


# ---- Validation endpoint (1C) ----

async def _get_model_metadata(db, model_id: UUID) -> dict:
    """Fetch dimensions and measures for validation context."""
    dims_q = await db.execute(
        select(Dimension).where(Dimension.model_id == model_id)
    )
    dims = [d.name for d in dims_q.scalars().all()]

    meas_q = await db.execute(
        select(Measure).where(Measure.model_id == model_id)
    )
    measures = [m.name for m in meas_q.scalars().all()]

    return {"dimensions": dims, "measures": measures}


_BLOCKED_MDX_FUNCTIONS = {
    "DRILLDOWNLEVEL", "DRILLUPLEVEL", "DRILLDOWNMEMBER",
    "DRILLDOWNMEMBERBOTTOM", "DRILLDOWNMEMBERTOP",
}


def _validate_expression(
    expression: str, surface: NamedSetSurface | None, set_names: Collection[str] = (),
) -> tuple[list[str], list[str]]:
    """Return (errors, warnings) for an MDX expression.

    ``surface`` is the model the caller writes the list for; ``None`` means the
    caller's own binding already decided the names.
    """
    errors: list[str] = []
    warnings: list[str] = []

    if not expression or not expression.strip():
        errors.append("Expression is empty")
        return errors, warnings

    upper = expression.upper()
    for blocked in _BLOCKED_MDX_FUNCTIONS:
        if blocked in upper:
            errors.append(f"Function {blocked} is not allowed in named sets")

    if upper.strip().startswith("SELECT"):
        warnings.append("Expression looks like a SELECT query rather than a set expression")

    if surface is not None:
        unknown = named_set_reference_error(expression, surface, set_names)
        if unknown:
            errors.append(unknown)

    return errors, warnings


async def _other_set_names(db, model_id: UUID, expression: str, *, exclude_id: UUID | None = None) -> set[str]:
    """The saved lists that *expression* may build on; read only when it names one."""
    if not _named_set_dependencies(expression):
        return set()
    query = select(NamedSet.name).where(NamedSet.model_id == model_id)
    if exclude_id is not None:
        query = query.where(NamedSet.id != exclude_id)
    return {name.lower() for name in (await db.execute(query)).scalars().all()}


async def _require_persona_binding(
    db, model: Model, current_user: CurrentUser, definition: dict,
) -> None:
    """A login fixed to a persona saves only a list that binds for that persona.

    It gets one answer whether a field is withheld or does not exist, so
    nothing is disclosed. Call this before the definition is compiled against
    the whole model. A modeller's own login writes for the draft model.
    """
    if draft_catalogue_requested(current_user, persona_id=None, deployed_only=False, query_scope=None):
        return
    candidate = _definition_candidate(NamedSetValidateRequest(
        **{key: definition[key] for key in _MDX_DEFINITION_FIELDS if definition.get(key) is not None},
    ))
    surface, persona, version = await _deployed_definition_context(
        db, model, current_user, persona_id=None, query_scope=None,
    )
    if not await _bind_deployed_definition(
        db, model, candidate, surface=surface, persona=persona, version=version,
        bearer=forward_user_token(current_user), query_scope=None, allow_draft_dependencies=True,
    ):
        raise HTTPException(status_code=422, detail=_DEFINITION_UNAVAILABLE)


async def _require_callers_model(
    db, model: Model, current_user: CurrentUser, definition: dict, *, exclude_id: UUID | None = None,
) -> None:
    """Refuse a list that names anything outside the model its author has (Bug-13434)."""
    await _require_persona_binding(db, model, current_user, definition)
    expression = definition.get("expression")
    # Compiling a builder definition refuses the fields the model does not have.
    if definition.get("list_type") == "sql_fixed" or definition.get("builder_definition") or not expression:
        return
    unknown = named_set_reference_error(
        expression, await ModelSurface.load(db, model.id),
        await _other_set_names(db, model.id, expression, exclude_id=exclude_id),
    )
    if unknown:
        raise HTTPException(status_code=422, detail=unknown)


async def _deployed_definition_context(
    db, model: Model, current_user: CurrentUser, *,
    persona_id: UUID | None, query_scope: dict | None,
) -> tuple[NamedSetSurface, Any, str]:
    """Resolve the deployed vocabulary and persona once for a consumer request."""
    expected_version = query_scope["_field_surface"]["deployed_version_id"] if query_scope else None
    persona = await _named_set_request_persona(db, model, current_user, persona_id, query_scope)
    catalogue = await deployed_family(
        db, model_id=model.id, family="dimensions", expected_version_id=expected_version,
    )
    surface = NamedSetSurface.from_objects(
        catalogue.snapshot.get("dimensions"), catalogue.snapshot.get("measures"),
        catalogue.snapshot.get("hierarchies"),
    )
    return surface, persona, catalogue.deployed_version_id


async def _bind_deployed_definition(
    db, model: Model, candidate: NamedSet, *, surface: NamedSetSurface,
    persona: Any | None, version: str, bearer: str, query_scope: dict | None,
    allow_draft_dependencies: bool,
) -> bool:
    definition = candidate.builder_definition
    if candidate.list_type == "sql_fixed" and definition["type"] in _DYNAMIC_BUILDER_TYPES:
        try:
            sql = await _build_refresh_sql(
                definition, model.id, model.slug, db, member_cap=_member_cap(), surface=surface,
            )
        except HTTPException:
            return False
        return await _probe_preview_sql(
            model.id, sql, version, bearer, str(persona.id) if persona else None, query_scope,
        )
    visible, _ = await _persona_visible_named_sets(
        db, [candidate], model=model, surface=surface, persona=persona, bearer=bearer,
        query_scope=query_scope, expected_deployed_version_id=version,
        allow_draft_dependencies=allow_draft_dependencies,
    )
    return bool(visible)


def _definition_candidate(
    body: NamedSetValidateRequest, model_metadata: dict | None = None,
) -> NamedSet:
    """Prepare a definition for inspection, including historical MDX expressions."""
    data = body.model_dump()
    definition = data["builder_definition"]
    try:
        if body.list_type == "sql_fixed":
            _validate_sql_fixed_builder(definition, member_cap=_member_cap())
        if definition or body.expression:
            _auto_compile(data, model_metadata)
    except (AttributeError, TypeError) as exc:
        raise HTTPException(status_code=422, detail="Invalid builder definition") from exc
    data["expression"] = data["expression"] or ""
    return NamedSet(name="", **data)


_DEFINITION_UNAVAILABLE = "Definition unavailable in current governed scope"


@router.post(
    "/validate",
    response_model=NamedSetValidateResponse,
    dependencies=[require_role("viewer")],
)
async def validate_named_set(
    project_id: UUID,
    model_id: UUID,
    body: NamedSetValidateRequest,
    current_user: CurrentUser = Depends(get_current_user),
    query_scope: Annotated[dict | None, Depends(requested_query_scope)] = None,
    persona_id: Annotated[UUID | None, Query()] = None,
) -> NamedSetValidateResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        model = await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        is_modeler = await caller_has_role(
            db, current_user, project_id, "modeler", model_id,
        )
        authoring = is_modeler and draft_catalogue_requested(
            current_user, persona_id=persona_id, deployed_only=False, query_scope=query_scope,
        )
        sql_list = body.list_type == "sql_fixed"
        model_metadata = await _get_model_metadata(db, model_id) if authoring and not sql_list else None
        try:
            candidate = _definition_candidate(body, model_metadata)
        except HTTPException as exc:
            return NamedSetValidateResponse(is_valid=False, errors=[str(exc.detail)])
        expression = candidate.expression
        definition = candidate.builder_definition

        if not authoring and (expression or sql_list):
            surface, persona, version = await _deployed_definition_context(
                db, model, current_user, persona_id=persona_id, query_scope=query_scope,
            )
            if not await _bind_deployed_definition(
                db, model, candidate,
                surface=surface, persona=persona, version=version,
                bearer=forward_user_token(current_user), query_scope=query_scope,
                allow_draft_dependencies=is_modeler,
            ):
                return NamedSetValidateResponse(
                    is_valid=False, errors=[_DEFINITION_UNAVAILABLE],
                )

        if sql_list:
            return NamedSetValidateResponse(
                is_valid=True, explanation=explain_definition(definition),
            )

        if not expression:
            return NamedSetValidateResponse(
                is_valid=False,
                errors=["No expression or builder_definition provided"],
            )

        errors, warnings = _validate_expression(
            expression,
            await ModelSurface.load(db, model_id) if authoring else None,
            await _other_set_names(db, model_id, expression) if authoring else (),
        )

        cost_band = "low"
        upper = expression.upper()
        if "TOPCOUNT" in upper or "BOTTOMCOUNT" in upper or "FILTER" in upper:
            cost_band = "medium"
        if "CROSSJOIN" in upper or "GENERATE" in upper:
            cost_band = "high"

        return NamedSetValidateResponse(
            is_valid=len(errors) == 0,
            errors=errors,
            warnings=warnings,
            explanation=explain_definition(definition) if definition else None,
            compiled_expression=expression if definition else None,
            estimated_cost_band=cost_band,
        )
    raise HTTPException(status_code=500, detail="DB session exhausted")


# ---- Preview endpoints (1D) ----

_FILTER_OPS = {"=": "=", "!=": "!=", ">": ">", "<": "<", ">=": ">=", "<=": "<="}




async def _resolve_dim_name(db, model_id: UUID, raw: str) -> str | None:
    result = await db.execute(
        select(Dimension.name).where(Dimension.model_id == model_id, Dimension.name == raw)
    )
    value = result.scalar_one_or_none()
    return value[0] if isinstance(value, (tuple, list)) and value else value


def _format_having_value(value: Any) -> str:
    """Render a HAVING literal whose value typing matches the MDX compiler
    (`named_list_compiler._compile_filter`) exactly.

    Bug-7256: the compiler quotes EVERY ``str`` value as a string literal —
    including a numeric-looking one like ``"1000"`` — and renders only genuine
    numeric (``int``/``float``) values bare. This preview formatter previously
    diverged: it ran ``float(text)`` on a string and, when that parsed, emitted
    the value BARE. That made the preview treat ``"1000"`` as a number while the
    deployed set treated it as a string, so the preview could silently
    contradict the deployed set on value typing. Mirror the compiler: bool →
    TRUE/FALSE, real numeric → bare, any string → quoted string literal.
    """
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, (int, float)):
        return str(value)
    # Any string is a string literal, matching the compiler which quotes every
    # str value regardless of whether it looks numeric. Escape embedded quotes.
    text = str(value)
    return "'" + text.replace("'", "''") + "'"


def _build_filter_predicate(
    conditions: list[dict],
    measure_aggs: dict[str, str],
    logic: str = "AND",
) -> tuple[str, list[str]]:
    """Build a HAVING clause whose semantics match the compiled MDX
    ``Filter([entity].Members, [Measures].[field] op value)``.

    The MDX `Filter` over a measure threshold is an aggregate test per member,
    so the preview must aggregate the measure per entity and apply the test in
    HAVING (not a row-level WHERE). Conditions whose field is not a known
    measure are dropped and reported as warnings so the preview never silently
    contradicts the deployed set (F-018-02).

    Returns the predicate and invalid fields. The owning query renderer plans
    every grouped measure value; it does not have to be a public list column.
    """
    clauses: list[str] = []
    dropped: list[str] = []
    for cond in conditions:
        field = cond.get("field", "")
        op = _FILTER_OPS.get(cond.get("operator", ""), None)
        value = cond.get("value", "")
        if not field or op is None or value == "":
            if field:
                dropped.append(field)
            continue
        agg = measure_aggs.get(field)
        if agg is None:
            dropped.append(field)
            continue
        clauses.append(f"{agg} {op} {_format_having_value(value)}")
    if not clauses:
        return "", dropped
    joiner = f" {logic} " if logic in ("AND", "OR") else " AND "
    return " HAVING " + joiner.join(clauses), dropped


async def _resolve_measures(db, model_id: UUID, fields: set[str]) -> dict[str, str]:
    """Name declared measures without overriding the router's aggregation.

    The GROUP BY makes these governed measure references aggregated. The
    router owns their defaults, including quantiles and period rules, equally
    in projection, HAVING and ORDER BY.
    """
    fields = {f for f in fields if f}
    if not fields:
        return {}
    result = await db.execute(
        select(Measure.name).where(Measure.model_id == model_id, Measure.name.in_(fields))
    )
    return {name: _safe_ident(name) for name in result.scalars().all()}


async def _probe_preview_sql(
    model_id: UUID, sql: str, deployed_version_id: str, bearer: str,
    persona_id: str | None, query_scope: dict | None,
) -> bool:
    return await named_set_visibility.probe_binds(
        model_id=model_id, sql=sql, persona_id=persona_id, bearer=bearer,
        expected_deployed_version_id=deployed_version_id,
        **{k: v for k, v in (query_scope or {}).items() if not k.startswith("_") and v},
    )


# Fixed preview warnings: the add-in selects its message by their opening
# words (excel-plugin utils/serviceFailure.ts previewReason).
_QUERY_SERVICE_UNAVAILABLE = (
    "The query service is temporarily unavailable. "
    "This does not mean the set has zero members — retry the preview later."
)
_LIST_QUERY_TIMED_OUT = (
    f"{SOURCE_QUERY_TIMED_OUT} This does not mean the set has zero members — "
    "preview a narrower list, or ask an administrator to raise the query timeout."
)
_REPORT_SET_DENIED = "Access to this list is denied."
_REPORT_SET_FAILED = "The list could not be evaluated."
_REPORT_SET_INCOMPLETE = "The complete list membership could not be retrieved."


def _report_gateway_refusal(status: int) -> NamedSetPreviewResponse | None:
    if status == 401:
        raise HTTPException(
            status_code=401, detail="Invalid or expired token", headers={"WWW-Authenticate": "Bearer"},
        )
    if status == 403:
        return NamedSetPreviewResponse(warnings=[_REPORT_SET_DENIED])
    if status in (429, 503):
        return NamedSetPreviewResponse(warnings=[_QUERY_SERVICE_UNAVAILABLE])
    return None


def _sql_list_preview_items(values: list[Any], item_limit: int) -> list[dict]:
    keys = [None if value is None else str(value) for value in values]
    captions = display_members(keys)
    return [
        {"ordinal": index, "caption": caption, "key": key, "sql_membership": True}
        for index, (key, (_, caption)) in enumerate(zip(keys[:item_limit], captions), start=1)
    ]


async def _preview_from_builder(
    bd: dict | None,
    expression: str | None,
    model_id: UUID,
    model_slug: str,
    bearer: str,
    db,
    persona_id: str | None = None,
    query_scope: dict | None = None,
    use_saved_query: bool = False,
    deployed_surface: NamedSetSurface | None = None,
    deployed_version_id: str | None = None,
    *,
    sql_membership: bool,
    item_limit: int = 100,
    worksheet: bool = False,
    client_kind: str | None = "maintenance",
) -> tuple[list[dict], str | None, list[str], int, bool, list[dict[str, str]] | None]:
    explanation = None
    items: list[dict] = []
    warnings: list[str] = []
    # Bug-7257: count/truncation MUST be computed over the FULL member set (or
    # the full row set the server-capped query returned), NOT over the 100-row
    # preview slice below. Deriving them from the slice loses any total above
    # 100 and mis-flags an exactly-100 set as truncated.
    total_count = 0
    truncated = False
    bound_source_columns: list[dict[str, str]] | None = None

    if bd:
        try:
            explanation = explain_definition(bd)
        except Exception:
            pass

    if bd and bd.get("type") == "fixedMembers":
        members = bd.get("members", [])
        # Bug-7257: full declared count/truncation, computed BEFORE the
        # members[:item_limit] preview slice below.
        total_count = len(members)
        truncated = len(members) > item_limit
        # Bug-5257: a member can be a plain string or a dict with key/caption
        # fields. Extract the string values so both fields are always strings,
        # not a whole dict.
        if sql_membership:
            values = [m.get("key", m.get("caption", "")) if isinstance(m, dict) else m for m in members]
            items = _sql_list_preview_items(values, item_limit)
        else:
            for i, member in enumerate(members[:item_limit]):
                if isinstance(member, dict):
                    key = str(member.get("key", ""))
                    caption = str(member.get("caption", key))
                else:
                    key = caption = str(member)
                items.append({"ordinal": i + 1, "caption": caption, "key": key})
    elif bd and bd.get("type") in _DYNAMIC_BUILDER_TYPES:
        # The list's saved query, built by the one builder refresh and the
        # query router use, run through the router under the caller's persona.
        sql = None
        try:
            recorded = recorded_list_query(bd, bd.get("refresh_context")) if use_saved_query else None
            if recorded:
                sql = saved_query_over_model(
                    recorded, model_slug,
                    persona_relation_names=await saved_query_persona_relations(model_id, model_slug, db),
                )
            elif use_saved_query and sql_membership:
                return [], None, [_DEFINITION_UNAVAILABLE], 0, False, None
            else:
                sql = await _build_refresh_sql(
                    bd, model_id, model_slug, db, member_cap=_member_cap(),
                    **({"surface": deployed_surface} if deployed_surface is not None else {}),
                )
        except HTTPException as exc:
            if deployed_surface is not None:
                return [], None, [_DEFINITION_UNAVAILABLE], 0, False, None
            warnings.append(
                f"Preview could not build the list's query: {exc.detail}"
            )
        if sql is not None:
            if deployed_version_id and not await _probe_preview_sql(
                model_id, sql, deployed_version_id, bearer, persona_id, query_scope,
            ):
                return [], None, [_DEFINITION_UNAVAILABLE], 0, False, None
            try:
                result = await _execute_via_router(
                    model_id, sql, bearer, persona_id=persona_id,
                    **({"exact_numbers": True} if worksheet else {}),
                    **({"client_kind": client_kind} if client_kind != "maintenance" else {}),
                    **({"query_scope": query_scope} if query_scope else {}),
                    **({"expected_deployed_version_id": deployed_version_id} if deployed_version_id else {}),
                )
                bound_source_columns = result.get("bound_source_columns")
                rows = result.get("rows", [])
                require_complete_list_result(
                    rows, query=sql, builder_type=bd["type"], member_cap=_member_cap(),
                    truncated=bool(result.get("truncated")),
                )
                # SQL lists use the same member policy as Refresh and live
                # IN-list evaluation. Count/slice members, never source rows.
                if sql_membership:
                    if worksheet and rows:
                        # Match query_list_members' first projection, including aliases.
                        column = next(iter(rows[0]), None)
                        source_type = (result.get("column_types") or {}).get(column)
                        if (source_type or "").strip().casefold() == "jsonb" and any(
                            not isinstance(value, str) for value in query_member_values(rows)
                        ):
                            return [], None, ["Expected serialized JSONB members."], 0, False, None
                    values = query_list_members(rows, data_type=bd.get("data_type", "string"))
                else:
                    values = distinct_list_members(
                        query_member_values(rows, include_null=True), include_null=True,
                    )
                total_count = len(values)
                truncated = len(values) > item_limit
                if sql_membership:
                    items = _sql_list_preview_items(values, item_limit)
                else:
                    for i, value in enumerate(values[:item_limit]):
                        items.append({
                            "ordinal": i + 1,
                            "caption": mdx_member_value(value) if value is None else str(value),
                            "key": None if value is None else str(value),
                        })
            except HTTPException:
                raise
            except RowSecurityDeniedError:
                # Bug-8453: a governance denial is not a broken expression.
                # Must be caught BEFORE the generic handler below, which would
                # tell the modeller to "fix the underlying expression".
                warnings.append(
                    "Row-level security denied you access to every row, so no "
                    "members could be previewed. This does NOT mean the set is "
                    "empty for other users — it reflects your own row-security "
                    "permissions on this model. Ask an administrator if you "
                    "believe you should have access."
                )
            except TimeoutError:
                log.warning("Preview query for a list of model %s took too long", model_id)
                warnings.append(_LIST_QUERY_TIMED_OUT)
            except ConnectionError as exc:
                # Bug-9072: a query-router outage is not a broken expression.
                log.warning("Preview query failed (router unavailable): %s", exc)
                warnings.append(_QUERY_SERVICE_UNAVAILABLE)
            except Exception as exc:
                # Bug-5927/Bug-5702 (F-018-GPT-02): a router execution
                # failure must surface as a visible preview warning, not a
                # silent "0 members" that looks like a legitimately empty set.
                log.warning("Preview query failed: %s", exc)
                warnings.append(
                    "Preview could not run the list's query: "
                    f"{exc}. This does not mean the set has zero members — "
                    "fix the definition and preview again."
                )
    else:
        # Bug-11068: a list written as an advanced expression has no saved
        # query, so no members can be listed here. That is a warning, not a
        # description: a consumer that sees no items and no warning reads the
        # list as truly empty.
        if not explanation and expression:
            warnings.append(
                "Preview is not supported for raw/advanced MDX expressions. "
                "Deploy the model and use a BI tool (Excel, Power BI) with an "
                "XMLA connection to see member results."
            )

    return items, explanation, warnings, total_count, truncated, bound_source_columns


@router.post(
    "/preview-by-definition",
    response_model=NamedSetPreviewResponse,
    dependencies=[require_role("viewer", embed_capability="query")],
)
async def preview_named_set_by_definition(
    project_id: UUID,
    model_id: UUID,
    body: NamedSetValidateRequest,
    request: Request,
    persona_id: UUID | None = Query(default=None),
    current_user: CurrentUser = Depends(get_current_user),
    query_scope: Annotated[dict | None, Depends(requested_query_scope)] = None,
) -> NamedSetPreviewResponse:
    """Preview a named set from expression/builder_definition without saving."""
    async for db in get_tenant_db(current_user.tenant_id):
        model = await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        is_modeler = await caller_has_role(
            db, current_user, project_id, "modeler", model_id,
        )
        authoring = is_modeler and draft_catalogue_requested(
            current_user, persona_id=persona_id, deployed_only=False, query_scope=query_scope,
        )
        candidate = _definition_candidate(body)
        definition = candidate.builder_definition
        sql_list = candidate.list_type == "sql_fixed"
        bearer = forward_user_token(current_user)
        surface = version = None
        effective_persona_id = str(persona_id) if persona_id else None
        if not authoring and (definition or candidate.expression):
            surface, persona, version = await _deployed_definition_context(
                db, model, current_user, persona_id=persona_id, query_scope=query_scope,
            )
            effective_persona_id = str(persona.id) if persona else None
            if (not sql_list or definition["type"] not in _DYNAMIC_BUILDER_TYPES) and not await _bind_deployed_definition(
                db, model, candidate,
                surface=surface, persona=persona, version=version, bearer=bearer,
                query_scope=query_scope, allow_draft_dependencies=is_modeler,
            ):
                return NamedSetPreviewResponse(warnings=[_DEFINITION_UNAVAILABLE])
        # Bug-5963: thread persona through the dynamic (topN/filter) preview
        # query so it runs under the same row-level security as a saved
        # named-set preview and KPI/plugin execution.
        items, explanation, warnings, total_count, truncated, bound_source_columns = await _preview_from_builder(
            definition, candidate.expression, model_id, model.slug, bearer, db,
            persona_id=effective_persona_id,
            deployed_surface=surface, deployed_version_id=version,
            sql_membership=sql_list,
            **({"query_scope": query_scope} if query_scope else {}),
        )
        return NamedSetPreviewResponse(
            items=items,
            total_count=total_count,
            truncated=truncated,
            explanation=explanation,
            warnings=warnings,
            bound_source_columns=(
                bound_source_columns
                if is_internal_request_header(request.headers.get(INTERNAL_BYPASS_HEADER))
                else None
            ),
        )
    raise HTTPException(status_code=500, detail="DB session exhausted")


@router.post(
    "/{named_set_id}/preview",
    response_model=NamedSetPreviewResponse,
    dependencies=[require_role("viewer", embed_capability="query")],
)
async def preview_named_set(
    project_id: UUID,
    model_id: UUID,
    named_set_id: UUID,
    request: Request,
    persona_id: UUID | None = Query(default=None),
    deployed_only: bool = Query(
        default=False,
        description=(
            "Preview the deployed definition. Viewer and scoped requests use "
            "the deployed definition by default. Unscoped Model Builder requests "
            "from modellers can preview drafts."
        ),
    ),
    current_user: CurrentUser = Depends(get_current_user),
    query_scope: Annotated[dict | None, Depends(requested_query_scope)] = None,
    full_members: Annotated[bool, Query()] = False,
    report_set: Annotated[bool, Query()] = False,
    worksheet_dimension: Annotated[str | None, Query()] = None,
    client_kind: Annotated[Literal["agent", "plugin"] | None, Query()] = None,
) -> NamedSetPreviewResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        model = await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        ns, served, persona, is_modeler = await _load_visible_named_set(
            db, model, named_set_id, current_user, persona_id=persona_id,
            query_scope=query_scope, deployed_only=deployed_only,
        )
        if served is None:
            # Reading the draft needs only modeller authority; running it
            # still uses the modeller's effective persona.
            persona = await _named_set_request_persona(db, model, current_user, persona_id, query_scope)
        surface = served.surface if served else None
        version = str(served.deployed_version_id) if served else None
        bearer = forward_user_token(current_user)
        internal = is_internal_request_header(request.headers.get(INTERNAL_BYPASS_HEADER))
        preview_origin = client_kind if client_kind != "agent" or internal else None

        # A stored list of a structured kind without its definition has no
        # members to work out; say so and how to repair it, never "empty".
        notice = stored_without_definition_notice(
            ns.name, ns.list_type, ns.builder_definition,
        )
        if notice:
            return NamedSetPreviewResponse(explanation=notice, warnings=[notice])

        if report_set or worksheet_dimension is not None:
            payload = {
                "project_id": str(project_id), "model_id": str(model_id),
                "deployed_version_id": version,
                "persona_id": str(persona.id) if persona else None,
                **{k: v for k, v in (query_scope or {}).items() if not k.startswith("_") and v},
            }
        if report_set and served and ns.list_type == "advanced_mdx":
            payload["name"] = ns.name
            # Execute reads this same catalogue through the model service.
            await db.rollback()
            try:
                response = await gateway_post("report-set/members", bearer, payload)
                if (failure := _report_gateway_refusal(response.status_code)) is not None:
                    return failure
                if response.status_code == 422:
                    refusal = response.json()
                    if isinstance(refusal, dict) and isinstance(detail := refusal.get("detail"), str):
                        return NamedSetPreviewResponse(warnings=[detail])
                response.raise_for_status()
                result = NamedSetPreviewResponse.model_validate(response.json())
            except (httpx.HTTPError, OSError, ValueError):
                return NamedSetPreviewResponse(warnings=[_REPORT_SET_FAILED])
            if (result.total_count != len(result.items) or result.truncated
                    or result.total_count > _member_cap()):
                return NamedSetPreviewResponse(warnings=[_REPORT_SET_INCOMPLETE])
            if ((result.items and not result.bind_dimension)
                    or any(not isinstance(item.get("key"), (str, bool)) for item in result.items)):
                return NamedSetPreviewResponse(warnings=[_REPORT_SET_FAILED])
            return result

        if worksheet_dimension is not None:
            if not served or ns.list_type != "sql_fixed" or not worksheet_dimension.strip():
                raise HTTPException(status_code=422, detail="A published SQL list and dimension are required.")
            worksheet_dimension = surface.resolve_dimension(worksheet_dimension)
            if not worksheet_dimension:
                raise HTTPException(status_code=422, detail="Dimension unavailable.")

        # Bug-5963: thread persona through the dynamic (topN/filter) preview
        # query so it runs under the same row-level security as KPI and
        # plugin execution instead of the unrestricted default context.
        items, explanation, warnings, total_count, truncated, bound_source_columns = await _preview_from_builder(
            ns.builder_definition, ns.expression, model_id, model.slug, bearer, db,
            persona_id=str(persona.id) if persona else None,
            use_saved_query=served is not None,
            deployed_surface=surface, deployed_version_id=version,
            sql_membership=ns.list_type == "sql_fixed",
            worksheet=bool(worksheet_dimension),
            **({"client_kind": preview_origin} if served is not None else {}),
            item_limit=(
                _member_cap() if worksheet_dimension or (
                    full_members and is_modeler and not deployed_only and ns.list_type == "sql_fixed"
                )
                else 100
            ),
            **({"query_scope": query_scope} if query_scope else {}),
        )
        if worksheet_dimension and not warnings and not truncated and items:
            payload.update(
                dimension=worksheet_dimension, list_type=ns.builder_definition.get("data_type"),
                values=[item["key"] for item in items],
            )
            await db.rollback()
            try:
                response = await gateway_post("report-set/members", bearer, payload)
                if (failure := _report_gateway_refusal(response.status_code)) is not None:
                    return failure
                response.raise_for_status()
                refs = response.json()["member_refs"]
                if (not isinstance(refs, list) or len(refs) != total_count or len(items) != total_count
                        or not all(isinstance(ref, str) and ref for ref in refs)):
                    raise ValueError("Incomplete worksheet references")
                for item, ref in zip(items, refs, strict=True):
                    item["member_ref"] = ref
            except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError):
                return NamedSetPreviewResponse(warnings=[
                    "The gateway could not identify every list member in the selected dimension."
                ])
        return NamedSetPreviewResponse(
            items=items,
            total_count=total_count,
            truncated=truncated,
            explanation=explanation,
            warnings=warnings,
            bound_source_columns=(
                bound_source_columns
                if internal
                else None
            ),
        )
    raise HTTPException(status_code=500, detail="DB session exhausted")


# ---- Refresh endpoint (v1b: compute-and-store) ----

# Bug-7938/Bug-7926: removed _REFRESH_MEMBER_CAP = 5000 — refresh now uses the
# same unified cap as create/update: min(NAMED_LIST_MEMBER_CAP, CEILING).


async def _with_saved_query(bd: dict | None, model_id: UUID, db) -> dict | None:
    """Store a calculated list's saved query beside its definition.

    The saved query is the model query the list's members are read from. It is
    built once, by ``_build_refresh_sql``, and every reader runs it through the
    query router under its own persona: the router for ``IN (@name)``, the
    preview, the add-in and the assistant. A definition that cannot be built
    yet keeps no saved query; refresh and preview then report why.
    """
    if not bd or bd.get("type") not in _DYNAMIC_BUILDER_TYPES:
        return bd
    out = {k: v for k, v in bd.items() if k != "saved_query"}
    model = await db.get(Model, model_id)
    if model is None:
        return out
    try:
        out["saved_query"] = await _build_refresh_sql(
            out, model_id, model.slug, db, member_cap=_member_cap(),
        )
    except HTTPException as exc:
        if exc.status_code == 409:
            raise
        pass
    return out


def _member_cap() -> int:
    return min(
        _settings.NAMED_LIST_MEMBER_CAP,
        _settings.NAMED_LIST_MEMBER_CAP_CEILING,
    )


def _check_entity_measure_conflict(dim: str, measure_name: str, operation: str) -> None:
    # Match the binder's identifier equivalence. A grouped reference with
    # this name resolves to the entity rather than the declared measure.
    if dim.lower() == measure_name.lower():
        raise HTTPException(
            status_code=409,
            detail=(
                f"{operation} cannot use measure '{measure_name}' because its "
                f"name conflicts with dimension '{dim}'. Rename one of "
                "these model fields and save the list again."
            ),
        )


async def _build_refresh_sql(
    bd: dict,
    model_id: UUID,
    model_slug: str,
    db,
    *,
    member_cap: int = 1000,
    surface: NamedSetSurface | None = None,
) -> str:
    """Build a calculated list's saved query: the model query its members
    are read from. Refresh, preview and the saved query stored with the
    definition all use this one builder.
    """
    btype = bd.get("type")

    if btype in {"topN", "filter"}:
        entity = bd.get("entity", "")
        dim = (
            surface.resolve_dimension(entity) if surface is not None
            else await _resolve_dim_name(db, model_id, entity)
        )
        if not dim:
            raise HTTPException(status_code=422, detail="Dimension not found in this model.")
        fields = ({bd.get("measure", "")} if btype == "topN" else
                  {condition.get("field", "") for condition in bd.get("conditions", [])})
        if surface is None:
            measures = await _resolve_measures(db, model_id, fields)
        else:
            measures = {
                name: _safe_ident(resolved[0])
                for name in fields if (resolved := surface.resolve_measure(name))
            }
        operation = "Top N" if btype == "topN" else "Filter"
        for name in measures:
            _check_entity_measure_conflict(dim, name, operation)
        count = int(bd.get("count", 10)) if btype == "topN" else member_cap + 1
        # Bug-7945: validate topN count upper bound.
        if btype == "topN" and count > member_cap:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"topN count ({count}) exceeds the member cap ({member_cap}). "
                    f"Reduce the count or increase the configured cap."
                ),
            )
        if btype == "topN" and bd.get("measure", "") not in measures:
            raise HTTPException(status_code=422, detail="Measure not found in this model.")
        having, dropped = ("", []) if btype == "topN" else _build_filter_predicate(
            bd.get("conditions", []), measures, bd.get("logic", "AND"))
        # Bug-7939: fail closed — if ANY condition was dropped or unknown,
        # reject the refresh rather than silently broadening membership.
        if dropped:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"Refresh cannot proceed: condition field(s) "
                    f"{', '.join(sorted(set(dropped)))} are not recognised measures. "
                    f"Fix the filter definition and retry."
                ),
            )
        entity_ident = _safe_ident(dim)
        if btype == "filter" and not having:
            # Bug-7939: zero surviving conditions = forbidden fallback.
            raise HTTPException(
                status_code=422,
                detail=(
                    "Refresh cannot proceed: no filter conditions survived validation. "
                    "At least one condition with a valid measure and operator is required."
                ),
            )
        # Bug-7945: LIMIT pushdown — fetch at most cap+1 so over-cap
        # rejection is preserved without streaming unbounded results.
        order = ""
        if btype == "topN":
            direction = "DESC" if bd.get("direction", "top") == "top" else "ASC"
            # Analysis Services ranks an empty value as zero. This is a
            # grouped semantic value, completed by the query owner.
            order = (
                f" ORDER BY COALESCE({measures[bd['measure']]}, 0) {direction}, "
                f"{entity_ident} ASC NULLS LAST"
            )
        return (
            f"SELECT {entity_ident} "
            f"FROM {_safe_ident(model_slug)} "
            f"GROUP BY {entity_ident}{having}{order} "
            f"LIMIT {count}"
        )

    if btype == "sql_query":
        # Bug-7947 / Bug-11588: imported or legacy definitions may bypass
        # create-time validation, so refresh runs the same validator again.
        _validate_sql_query_builder(bd)
        query = bd["query"].strip()
        # Bug-7945: wrap in a LIMIT for sql_query too.
        # Always wrap in a subquery with LIMIT to bound result set size,
        # regardless of whether the user wrote a LIMIT — the outer cap
        # is the defense-in-depth bound.
        query = f"SELECT * FROM ({query}) AS _sq LIMIT {member_cap + 1}"
        return query

    raise HTTPException(status_code=400, detail=f"Cannot refresh definition type '{btype}'.")


@router.post(
    "/{named_set_id}/refresh",
    response_model=NamedSetRefreshResponse,
    dependencies=[require_role("modeler")],
)
async def refresh_named_list(
    project_id: UUID,
    model_id: UUID,
    named_set_id: UUID,
    request: Request,
    current_user: CurrentUser = Depends(get_current_user),
    query_scope: Annotated[dict | None, Depends(requested_query_scope)] = None,
) -> NamedSetRefreshResponse:
    if query_scope and any(query_scope.get(key) for key in ("fact_group_id", "model_fact_groups", "model_personas")):
        raise HTTPException(status_code=409, detail="A scoped preview cannot replace global named-list membership; use Preview")
    """Refresh a dynamic named list by executing its definition query.

    Computes members from the source data and stores them. Only valid for
    dynamic definition types (topN, filter, sql_query). Fixed-member lists
    cannot be refreshed. Members remain draft-only until model Save + Deploy;
    the response explicitly reports that publication is required.
    """
    async for db in get_tenant_db(current_user.tenant_id):
        model = await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        ns = await load_scoped_record(db, NamedSet, named_set_id, model_id=model_id)
        if ns is None:
            raise HTTPException(status_code=404, detail="Named set not found")

        if ns.list_type != "sql_fixed":
            raise HTTPException(
                status_code=400,
                detail="Only Tessallite Named Lists (sql_fixed) support refresh.",
            )

        bd = ns.builder_definition
        if not isinstance(bd, dict):
            raise HTTPException(status_code=400, detail="Named list has no builder definition.")

        btype = bd.get("type")
        if btype not in _DYNAMIC_BUILDER_TYPES:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Refresh is only available for dynamic definition types "
                    f"(topN, filter, sql_query). This list uses '{btype}'."
                ),
            )

        # Bug-7938/Bug-7926: unified cap — same as create/update.
        member_cap = min(
            _settings.NAMED_LIST_MEMBER_CAP,
            _settings.NAMED_LIST_MEMBER_CAP_CEILING,
        )

        bearer = forward_user_token(current_user)
        sql = await _build_refresh_sql(
            bd, model_id, model.slug, db, member_cap=member_cap,
        )

        # Bug-9893 (audit row R6): the stored membership is only as narrow as
        # the context that computed it, and it is then served to EVERY persona.
        # Resolve the refreshing caller's effective persona EXPLICITLY rather
        # than letting the router resolve it implicitly, so the context
        # recorded beside the members is the context that actually produced
        # them and the serve-time gate can decide whether a given persona may
        # be served these members or must evaluate the list live.
        refresh_persona = await resolve_effective_persona(
            db, current_user=current_user, model_id=model_id,
            requested_persona_id=None,
        )
        refresh_persona_id = (
            str(refresh_persona.id) if refresh_persona is not None else None
        )

        try:
            result = await _execute_via_router(
                model_id, sql, bearer, timeout_s=60.0,
                persona_id=refresh_persona_id,
            )
        except RowSecurityDeniedError:
            # Bug-8453 [fail closed]: a deny-all returns HTTP 200 with zero
            # rows. Treating that as the refresh result would OVERWRITE a good
            # named list with an empty membership and persist it for every
            # user — a destructive write caused purely by the refreshing
            # caller's own permissions. Same "preserve members" contract as
            # Bug-7939, but reported as the permissions problem it is.
            raise HTTPException(
                status_code=403,
                detail=(
                    "Row-level security denies you access to every row of this "
                    "model, so the member list cannot be refreshed from your "
                    "account. The existing members have been left unchanged. "
                    "Ask an administrator to refresh it, or to grant you access."
                ),
            )
        except TimeoutError as exc:
            raise HTTPException(
                status_code=504,
                detail=(
                    "The query for the member list took too long, so the list was "
                    "not refreshed. The existing members have been left unchanged."
                ),
            ) from exc
        except ConnectionError as exc:
            # Bug-9072: distinguish a router outage from a user-caused error.
            raise HTTPException(
                status_code=503,
                detail=(
                    "The query service is temporarily unavailable, so the member "
                    "list cannot be refreshed right now. The existing members have "
                    "been left unchanged. Retry later."
                ),
            ) from exc
        except Exception as exc:
            # Bug-7939: preserve members on failure.
            raise HTTPException(
                status_code=502,
                detail=f"Refresh query failed: {exc}",
            )

        rows = result.get("rows", [])
        try:
            require_complete_list_result(
                rows, query=sql, builder_type=bd["type"], member_cap=member_cap,
                truncated=bool(result.get("truncated")),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"Named list '{ns.name}' {exc}") from exc
        data_type = bd.get("data_type", "string")
        members = distinct_list_members(
            (_normalize_sql_list_member(value, data_type, f"Refresh value at row {i}")
             for i, value in enumerate(query_member_values(rows, include_null=True), start=1)),
            include_null=True, numeric=data_type == "number",
        )

        # Bug-7943: zero-row refresh succeeds but surfaces a warning in the
        # version summary so the UI / history can distinguish "definition
        # legitimately matches nothing" from "never refreshed".
        summary = f"Refreshed: {len(members)} members computed"
        if len(members) == 0:
            summary = "Refreshed: 0 members computed (definition returned no matching rows)"

        # Bug-7982 (opus5 finding 4): the refresh rewrites the list members
        # (definition), so it must serialise with Save/revert. Acquire the lock
        # ONLY now — AFTER the up-to-60s source query has returned — never across
        # that external call, so a slow refresh cannot pin the per-model lock and
        # block every other writer on the model for up to a minute. (The pooled
        # connection is held for the whole request regardless; the lock is the
        # cross-request serialiser this defers.)
        await acquire_model_definition_lock(db, model_id)
        # Re-read the committed definition under the lock. If the set was edited
        # (or a model revert restored a different definition) DURING the refresh
        # query, the members we just computed are against a stale definition —
        # writing them would silently clobber the concurrent change and persist
        # members matching neither definition (the Bug-7982 lost-write class).
        try:
            await db.refresh(ns)
        except ObjectDeletedError:
            # The set was deleted (e.g. dropped by a concurrent revert) — nothing
            # to refresh into. This is a real conflict, not an infra fault.
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    "The named list was removed while the refresh was running. "
                    "Re-run the refresh."
                ),
            )
        except Exception:
            # An infrastructure fault (connection reset, timeout, ...) must NOT be
            # mislabelled as a conflict that tells the user to retry forever.
            log.exception(
                "named-set refresh: re-reading %s under the lock failed", named_set_id
            )
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Could not finalise the refresh due to a backend error.",
            )
        current_bd = ns.builder_definition if isinstance(ns.builder_definition, dict) else None
        if current_bd != bd:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    "The named list definition changed while the refresh was "
                    "running. Re-run the refresh so the members match the current "
                    "definition."
                ),
            )

        # Build the new definition from the RE-READ committed value, never the
        # pre-call copy, so nothing is silently overwritten.
        updated_bd = dict(current_bd)
        updated_bd["members"] = members
        refreshed_at = datetime.now(timezone.utc).isoformat()
        updated_bd["last_refreshed_at"] = refreshed_at
        # Bug-9893: the refresh context travels WITH the membership. The
        # snapshot serialiser copies ``builder_definition`` verbatim, so it
        # reaches the deployed snapshot the resolver reads. ``principal_id`` is
        # the identity the row-security compiler keys on
        # (``Principal.user_identity``); ``probe_sql`` is the model query the
        # members came from, which a persona that may NOT be served these
        # members re-evaluates live over its own surface.
        updated_bd["refresh_context"] = {
            "principal_id": current_user.email or current_user.user_id,
            "persona_id": refresh_persona_id,
            "bypass_row_security": bool(
                refresh_persona is not None
                and getattr(refresh_persona, "bypass_row_security", False)
            ),
            "refreshed_at": refreshed_at,
            "probe_sql": sql,
        }
        updated_bd["saved_query"] = sql
        ns.builder_definition = updated_bd

        await _create_version(db, ns, current_user.email, summary)
        await db.commit()
        await db.refresh(ns)
        response = _decorate_named_set_response(
            ns, await _model_source_system(db, model_id),
            include_refresh_result=True,
        )
        return NamedSetRefreshResponse(**response.model_dump(), deploy_required=True)
    raise HTTPException(status_code=500, detail="DB session exhausted")


# ---- Version History endpoints (Phase 4) ----

@router.get(
    "/{named_set_id}/versions",
    response_model=list[VersionResponse],
    dependencies=[require_role("viewer")],
)
async def list_named_set_versions(
    project_id: UUID,
    model_id: UUID,
    named_set_id: UUID,
    persona_id: Annotated[UUID | None, Query()] = None,
    current_user: CurrentUser = Depends(get_current_user),
    query_scope: Annotated[dict | None, Depends(requested_query_scope)] = None,
) -> list[VersionResponse]:
    async for db in get_tenant_db(current_user.tenant_id):
        model = await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        ns, served, *_ = await _load_visible_named_set(
            db, model, named_set_id, current_user, persona_id=persona_id, query_scope=query_scope,
        )
        authoring = served is None
        query = (
            select(NamedSetVersion)
            .where(NamedSetVersion.named_set_id == named_set_id)
            .order_by(NamedSetVersion.version_number.desc())
        )
        if not authoring:
            # Named-set edits are not deployment events. The current deployed
            # model snapshot is the only proof that an edit was published.
            deployed_saved_at = select(ModelVersion.created_at).where(
                ModelVersion.id == served.deployed_version_id,
            ).scalar_subquery()
            query = query.where(NamedSetVersion.changed_at <= deployed_saved_at)
            published = _named_set_version_snapshot(ns)
            published["builder_definition"] = _reader_builder_definition(published["builder_definition"])

        result = await db.execute(query)
        versions = []
        for row in result.scalars():
            snapshot = dict(row.snapshot)
            for key in (
                CERTIFICATION_VERSION_KEY,
                CERTIFICATION_EVENT_KEY,
                CERTIFICATION_REPLAY_KEY,
                CERTIFICATION_DEPLOYMENT_KEY,
                PUBLISHED_CERTIFICATION_KEY,
            ):
                snapshot.pop(key, None)
            snapshot["builder_definition"] = _reader_builder_definition(snapshot.get("builder_definition"))
            if not authoring:
                if any(snapshot.get(field) != published[field] for field in _DEFINITION_FIELDS):
                    continue
                return [VersionResponse(
                    id=row.id, version_number=row.version_number,
                    changed_at=row.changed_at, snapshot=published,
                )]
            versions.append(VersionResponse(
                id=row.id, version_number=row.version_number, changed_at=row.changed_at,
                changed_by=row.changed_by, change_summary=row.change_summary, snapshot=snapshot,
            ))
        return versions
    return []


@router.post(
    "/{named_set_id}/versions/{version_number}/revert",
    response_model=NamedSetResponse,
    dependencies=[require_role("modeler")],
)
async def revert_named_set_version(
    project_id: UUID,
    model_id: UUID,
    named_set_id: UUID,
    version_number: int,
    current_user: CurrentUser = Depends(get_current_user),
) -> NamedSetResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        model = await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        # Bug-7982: serialise definition/governance writes against Save/revert.
        await acquire_model_definition_lock(db, model_id)
        ns = await load_scoped_record(db, NamedSet, named_set_id, model_id=model_id)
        if ns is None:
            raise HTTPException(status_code=404, detail="Named set not found")
        result = await db.execute(
            select(NamedSetVersion)
            .where(NamedSetVersion.named_set_id == named_set_id)
            .where(NamedSetVersion.version_number == version_number)
        )
        version = result.scalar_one_or_none()
        if version is None:
            raise HTTPException(status_code=404, detail=f"Version {version_number} not found")

        snap = dict(version.snapshot)

        # Bug-5931/Bug-5709 (F-018-GPT-07/F-018-R14): a historical snapshot
        # is not automatically valid against TODAY's model — dimensions,
        # hierarchies, or measures the snapshot referenced may since have
        # been renamed or removed. Run the same current-model validation
        # `validate_named_set` uses (not a parallel/stricter check) before
        # committing the restore, so a hard-invalid expression (a blocked
        # MDX function, or an empty expression) is rejected with a clear
        # error instead of silently becoming the set's live definition —
        # only discovered later by preview or a BI client.
        restored_expression = snap.get("expression")
        restored_builder_definition = snap.get("builder_definition")
        restored_list_type = snap.get("list_type", ns.list_type)
        await _require_persona_binding(db, model, current_user, {
            "list_type": restored_list_type, "builder_definition": restored_builder_definition,
            "expression": None if restored_builder_definition else restored_expression,
        })
        model_metadata = await _get_model_metadata(db, model_id)
        # Bug-7940: sql_fixed lists do not compile to MDX — skip the
        # compile_definition call (same as _auto_compile and update path).
        if restored_list_type == "sql_fixed":
            restored_expression = ""
        elif restored_builder_definition:
            try:
                restored_expression = compile_definition(
                    restored_builder_definition, model_metadata,
                )
            except CompilationError as exc:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"Cannot revert to version {version_number}: its builder "
                        f"definition no longer compiles against the current model: {exc}"
                    ),
                ) from exc
        revert_warnings: list[str] = []
        if restored_expression:
            revert_errors, revert_warnings = _validate_expression(
                restored_expression, await ModelSurface.load(db, model_id),
                await _other_set_names(db, model_id, restored_expression, exclude_id=ns.id),
            )
            if revert_errors:
                # Plain-string detail, matching every other error response in
                # this file — the frontend's error state is string-typed and
                # renders `detail` directly, so a dict here would crash the
                # panel (React "objects are not valid as a child").
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"Cannot revert to version {version_number}: its "
                        "expression is not valid against the current model: "
                        + "; ".join(revert_errors)
                    ),
                )

        # F-018-05: a revert restores the *definition*, never the governance
        # state. `certification_status` is deliberately excluded so a modeler
        # cannot re-certify a set by reverting to a snapshot that was certified
        # before an admin deprecated it (certify/deprecate require admin). The
        # set keeps its current certification status; if the reverted definition
        # differs from the certified one, the standard auto-demote in
        # `update_named_set` does not apply here, so we demote a certified set to
        # draft when the restored definition is not identical.
        # Bug-8316 / Bug-10206: validate the restored name BEFORE mutating the
        # set. The name collision must be caught here, under the model lock:
        # once the name is assigned, any later query (the version-number
        # lookup in _create_version) autoflushes it and the unique index
        # fires outside every handler.
        restored_name = snap.get("name", ns.name)
        _validate_reference_name(restored_name, restored_list_type, persisted=True)
        if restored_name.lower() != ns.name.lower():
            if await _named_set_holding_reference(db, model_id, restored_name, exclude_id=ns.id) is not None:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=_revert_name_conflict_detail(version_number, restored_name),
                )
        # Bug-10231: a revert that lands the set in sql_fixed (renamed or not)
        # re-enters the shared @ namespace and must pass the same check.
        if restored_list_type == "sql_fixed" and (
            ns.list_type != "sql_fixed" or restored_name.lower() != ns.name.lower()
        ):
            await _check_parameter_namespace_collision(db, model_id, restored_name)

        if "builder_definition" in snap:
            snap["builder_definition"] = await _save_calculated_definition(
                restored_builder_definition, model_id, db,
                current=ns.builder_definition if restored_list_type == ns.list_type else None,
            )

        if "expression" in snap or restored_builder_definition or restored_list_type == "sql_fixed":
            snap["expression"] = restored_expression

        prior_status = ns.certification_status
        was_reported = missing_definition_error(
            ns.name, ns.list_type, ns.builder_definition,
        ) is not None
        restorable = (
            "name", "display_name", "description", "display_folder",
            "expression", "builder_definition", "list_type", "scope", "dimensions",
        )
        definition_changed = any(
            k in snap and getattr(ns, k) != snap[k] for k in restorable
        )
        for k in restorable:
            if k in snap:
                setattr(ns, k, snap[k])
        if definition_changed and prior_status in ("certified", "shared"):
            ns.certification_status = "draft"
        # A revert puts back a version the list already had, also one saved
        # without its definition; that list is then reported in Model Health
        # with how to repair it, and a revert to a sound version closes the
        # report.
        reported = missing_definition_error(
            ns.name, ns.list_type, ns.builder_definition,
        ) is not None

        # Bug-5931: a passable-but-suspect restore (see _validate_expression's
        # warning/error split) must still be visible somewhere, since NamedSetResponse has no
        # warnings field. Record it in the version history summary, which the
        # UI already surfaces per version, rather than silently proceeding.
        summary = f"Reverted to version {version_number}"
        if reported:
            summary += " (the list has no definition; see Model Health)"
        if revert_warnings:
            summary += " (warnings: " + "; ".join(revert_warnings) + ")"
        # The pre-check above runs under the model lock; this handler contains
        # a writer that bypassed it. It covers the whole mutation (the
        # version-number query autoflushes the rename) and reports a name
        # conflict only for the name constraints.
        try:
            if reported or was_reported:
                await reconcile_named_list_definition_alert(
                    db, model_id=model_id, named_set_id=ns.id, name=ns.name,
                    list_type=ns.list_type,
                    builder_definition=ns.builder_definition,
                )
            await _create_version(db, ns, current_user.email, summary)
            await db.commit()
        except IntegrityError as exc:
            await db.rollback()
            if integrity_constraint_name(exc) not in _NAMED_SET_NAME_CONSTRAINTS:
                raise
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=_revert_name_conflict_detail(version_number, restored_name),
            ) from exc
        await db.refresh(ns)
        return _decorate_named_set_response(
            ns, await _model_source_system(db, model_id),
        )
    raise HTTPException(status_code=500, detail="DB session exhausted")


# ---- Certification endpoints (Phase 4) ----

@router.post(
    "/{named_set_id}/certify",
    response_model=NamedSetResponse,
    dependencies=[require_role("admin")],
)
async def certify_named_set(
    project_id: UUID,
    model_id: UUID,
    named_set_id: UUID,
    _body: CertifyRequest,
    current_user: CurrentUser = Depends(get_current_user),
) -> NamedSetResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        model = await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        # Bug-7982: serialise governance writes against Save/revert.
        await acquire_model_definition_lock(db, model_id)
        ns = await load_scoped_record(db, NamedSet, named_set_id, model_id=model_id)
        if ns is None:
            raise HTTPException(status_code=404, detail="Named set not found")
        if ns.certification_status == "certified":
            publication = await _published_certification(db, model, ns)
            if publication is None or publication.status == "certified":
                return _decorate_named_set_response(
                    ns, await _model_source_system(db, model_id),
                )
        ns.certification_status = "certified"
        await _create_version(db, ns, current_user.email, "Certified", explicit_certification=True)
        await db.commit()
        await db.refresh(ns)
        return _decorate_named_set_response(
            ns, await _model_source_system(db, model_id),
        )
    raise HTTPException(status_code=500, detail="DB session exhausted")


@router.post(
    "/{named_set_id}/deprecate",
    response_model=NamedSetResponse,
    dependencies=[require_role("admin")],
)
async def deprecate_named_set(
    project_id: UUID,
    model_id: UUID,
    named_set_id: UUID,
    body: DeprecateRequest,
    current_user: CurrentUser = Depends(get_current_user),
) -> NamedSetResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        # Bug-7982: serialise governance writes against Save/revert.
        await acquire_model_definition_lock(db, model_id)
        ns = await load_scoped_record(db, NamedSet, named_set_id, model_id=model_id)
        if ns is None:
            raise HTTPException(status_code=404, detail="Named set not found")
        # Bug-5259: validate that replacement_id (if supplied) references
        # an existing named set in the same model. Without this check, a
        # caller could point the deprecation at a nonexistent or cross-model
        # named set, producing a dangling reference.
        if body.replacement_id is not None:
            # Bug-7264: reject self-replacement — a set cannot be its own successor.
            if body.replacement_id == named_set_id:
                raise HTTPException(
                    status_code=422,
                    detail="A named set cannot name itself as its replacement.",
                )
            replacement = await load_scoped_record(db, NamedSet, body.replacement_id, model_id=model_id)
            if replacement is None:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "replacement_id must reference an existing named set "
                        "in the same model."
                    ),
                )
        ns.certification_status = "deprecated"
        ns.replacement_id = body.replacement_id
        summary = "Deprecated"
        if body.replacement_id:
            summary += f" (replacement: {body.replacement_id})"
        await _create_version(db, ns, current_user.email, summary, explicit_certification=True)
        await db.commit()
        await db.refresh(ns)
        return _decorate_named_set_response(
            ns, await _model_source_system(db, model_id),
        )
    raise HTTPException(status_code=500, detail="DB session exhausted")


# ---- Usage Tracking endpoint (Phase 5) ----

# Bug-7260: per-user per-set usage row cap to prevent unbounded growth.
_USAGE_CAP_PER_USER_PER_SET = 100


@router.post(
    "/{named_set_id}/usage",
    response_model=EntityUsageResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[require_role("viewer")],
)
async def report_named_set_usage(
    project_id: UUID,
    model_id: UUID,
    named_set_id: UUID,
    body: EntityUsageCreate,
    current_user: CurrentUser = Depends(get_current_user),
    persona_id: UUID | None = Query(default=None),
    query_scope: Annotated[dict | None, Depends(requested_query_scope)] = None,
) -> EntityUsageResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        model = await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await _admit_named_set_usage(
            db, model, named_set_id, current_user, persona_id=persona_id, query_scope=query_scope,
        )
        usage = NamedSetUsage(
            id=uuid4(),
            named_set_id=named_set_id,
            workbook_id=body.workbook_id,
            worksheet=body.worksheet,
            cell_reference=body.cell_reference,
            usage_type=body.usage_type,
            reported_by=current_user.email,
            actor_account_id=current_user.account_id,
            reported_at=datetime.now(timezone.utc),
        )
        # Bug-10205: the acknowledgement is built before any database work so
        # it never reads a rolled-back or expired ORM instance.
        ack = EntityUsageResponse.model_validate(usage, from_attributes=True)
        db.add(usage)
        # opus5 finding 8: usage is fire-and-forget telemetry. Its insert takes
        # FOR KEY SHARE on the parent set, so a concurrent model revert (which
        # deletes + reinserts the set) can make the FK check fail at the flush
        # or at the commit. Telemetry must NEVER surface a 500 to the Excel
        # client: roll back first, then acknowledge.
        try:
            await db.flush()
        except IntegrityError:
            await db.rollback()
            log.warning(
                "named-set usage insert for %s lost to a concurrent revert; "
                "acknowledged without persisting.", named_set_id,
            )
            return ack
        # Bug-7260: rotate this user's rows for this set down to the cap. It
        # runs in a SAVEPOINT so a rotation failure rolls back only the
        # rotation and never poisons the insert's transaction. Ordering is
        # total (reported_at, id) so concurrent reporters prune the same rows;
        # a burst can exceed the cap transiently until the next report prunes.
        try:
            async with db.begin_nested():
                overflow = (
                    await db.execute(
                        select(NamedSetUsage.id)
                        .where(
                            NamedSetUsage.named_set_id == named_set_id,
                            # The reporter's own rows: by account, or by the
                            # label when the session carries no account.
                            NamedSetUsage.actor_account_id == current_user.account_id
                            if current_user.account_id is not None
                            else NamedSetUsage.reported_by == current_user.email,
                        )
                        .order_by(
                            NamedSetUsage.reported_at.desc(),
                            NamedSetUsage.id.desc(),
                        )
                        .offset(_USAGE_CAP_PER_USER_PER_SET)
                    )
                ).scalars().all()
                if overflow:
                    await db.execute(
                        sa_delete(NamedSetUsage)
                        .where(NamedSetUsage.id.in_(overflow))
                        .execution_options(synchronize_session=False)
                    )
        except SQLAlchemyError:
            log.warning(
                "Bug-7260: usage rotation for named set %s failed; the report "
                "is kept and the next report retries the rotation.",
                named_set_id, exc_info=True,
            )
        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()
            log.warning(
                "named-set usage insert for %s lost to a concurrent revert; "
                "acknowledged without persisting.", named_set_id,
            )
            return ack
        return ack
    raise HTTPException(status_code=500, detail="DB session exhausted")


@router.get(
    "/{named_set_id}/usage",
    response_model=list[EntityUsageResponse],
    dependencies=[require_role("viewer")],
)
async def list_named_set_usage(
    project_id: UUID,
    model_id: UUID,
    named_set_id: UUID,
    current_user: CurrentUser = Depends(get_current_user),
    persona_id: UUID | None = Query(default=None),
    query_scope: Annotated[dict | None, Depends(requested_query_scope)] = None,
) -> list[EntityUsageResponse]:
    async for db in get_tenant_db(current_user.tenant_id):
        model = await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await _admit_named_set_usage(
            db, model, named_set_id, current_user, persona_id=persona_id, query_scope=query_scope,
        )
        result = await db.execute(
            select(NamedSetUsage)
            .where(
                NamedSetUsage.named_set_id == named_set_id,
                query_activity_scope(current_user, NamedSetUsage.actor_account_id),
            )
            .order_by(NamedSetUsage.reported_at.desc())
        )
        return [EntityUsageResponse.model_validate(u, from_attributes=True) for u in result.scalars().all()]
    return []


async def _execute_via_router(
    model_id: UUID,
    query: str,
    bearer: str,
    timeout_s: float | None = None,
    persona_id: str | None = None,
    query_scope: dict | None = None,
    expected_deployed_version_id: str | None = None,
    exact_numbers: bool = False,
    client_kind: str | None = "maintenance",
) -> dict:
    """POST a SQL query to the query-router's /execute endpoint.

    Bug-8453: raises :class:`RowSecurityDeniedError` when the router reports the
    deny-all row-security sentinel. Without this the caller sees an ordinary
    HTTP 200 with zero rows and cannot distinguish "this set genuinely has no
    members" from "you are not permitted to see any of them" — and on the
    refresh path it would PERSIST that empty membership over a good list.

    Bug-5963: *persona_id* is forwarded so a dynamic (topN/filter) named-set
    preview is executed through the same effective-persona path as KPI
    evaluation and plugin execution -- previously this always ran
    persona-blind, so a preview could surface a member universe the active
    persona's row-level security would otherwise exclude.
    """
    url = f"{_settings.QUERY_ROUTER_URL}/api/v1/execute"
    # Bug-13236: the router waits on the source; end this task's read-only
    # metadata transactions first so they hold no locks meanwhile.
    await release_task_sessions()
    headers = {"Authorization": f"Bearer {bearer}", **internal_request_headers()}
    body: dict = {
        "model_id": str(model_id),
        "raw_query": query,
        "protocol": "jdbc",
        "client_kind": client_kind,
    }
    if persona_id is not None:
        body["persona_id"] = persona_id
    if expected_deployed_version_id is not None:
        body["expected_deployed_version_id"] = expected_deployed_version_id
    body.update({k: v for k, v in (query_scope or {}).items() if not k.startswith("_") and v})
    if timeout_s is None:
        timeout_s = source_query_wait_seconds()
    async with httpx.AsyncClient(timeout=timeout_s) as client:
        try:
            resp = await client.post(url, json=body, headers=headers)
        except httpx.ReadTimeout as exc:
            raise TimeoutError(SOURCE_QUERY_TIMED_OUT) from exc
        if resp.status_code in (408, 504):
            raise TimeoutError(SOURCE_QUERY_TIMED_OUT)
        if resp.status_code >= 400:
            detail = router_refusal_text(resp)
            if resp.status_code == 409 and expected_deployed_version_id is not None:
                raise HTTPException(status_code=409, detail=NAMED_SET_DEPLOYMENT_CONFLICT_DETAIL)
            # Bug-9072: distinguish a query-router outage (5xx) from a user-
            # facing rejection (4xx) so callers can report an outage as such
            # instead of telling the user their definition is wrong.
            if resp.status_code >= 500:
                raise ConnectionError(
                    f"Query router is unavailable (HTTP {resp.status_code}): {detail}"
                )
            raise ValueError(detail)
        payload = resp.json(parse_float=Decimal) if exact_numbers else resp.json()
        # Bug-8453: classify through the shared execute contract, never by
        # testing whether ``rows`` is empty.
        if execute_response_denied_all(payload):
            raise RowSecurityDeniedError(
                "Row-level security denied access to every row for this query."
            )
        return payload
