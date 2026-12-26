"""Row-security rule CRUD + simulate-as-user preview (Phase 5.1.D).

Two rule shapes are stored in a single table (see
``shared/db/models.py::RowSecurityRule``); the shape invariant is
enforced by the pydantic validator + a DB CHECK constraint.

The simulate endpoint shares its compilation path with the query router
via :mod:`shared.security` — a single source of truth means the preview
is what the user will actually get at query time.
"""
from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

import logging

from shared.audit.impersonation import record_impersonation
from shared.audit.logger import audit_required
from shared.auth.project_access import load_scoped_record
from shared.webhooks.dispatcher import emit_webhook_logged as emit_webhook
from shared.db.models import (
    Dimension,
    Model,
    ModelColumn,
    ModelTable,
    RowSecurityRule,
)
from shared.db.session import get_tenant_db
from shared.deploy_resolver_core import load_deployed_snapshot
from shared.model_snapshot.import_contracts import SnapshotSchemaError, validate_snapshot_row_security
from shared.schemas.pydantic_models import (
    RowSecurityRuleCreate,
    RowSecurityRuleResponse,
    RowSecurityRuleUpdate,
    RowSecuritySimulateRequest,
    RowSecuritySimulateResponse,
)
from shared.security import (
    Principal,
    RowSecurityCompileError,
    compile_row_security,
)
from shared.security.model_connector import resolve_model_connector as _resolve_model_connector
from shared.security.model_connector import validate_declared_role_predicate
from shared.security.predicate_compiler import RowSecurityDimensionError
from shared.db.transaction_release import release_task_sessions
from src.api._model_lock import acquire_model_definition_lock
from src.api._security_epoch import bump_security_epoch
from src.auth.middleware import (
    CurrentUser,
    forbid_embed_user,
    is_human_tenant_admin_or_system_admin,
)
from src.auth.rbac import require_role
from src.api._scope import ensure_model_in_project, model_not_found
from src.deployed_metadata import DeployedMetadataInvalidError

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/projects/{project_id}/models/{model_id}/row-security",
    tags=["row-security"],
)


# Bug-8870: the cloned ``_get_scoped_model`` replaced with
# ``_scope.ensure_model_in_project``. Thin positional wrapper kept to avoid
# rewriting every call site in one lane.


async def _get_scoped_rule(
    db, project_id: UUID, model_id: UUID, rule_id: UUID
) -> tuple[Model, RowSecurityRule]:
    model = await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
    rule = await load_scoped_record(db, RowSecurityRule, rule_id, model_id=model_id)
    if rule is None:
        raise HTTPException(status_code=404, detail="Row-security rule not found")
    return model, rule


async def _validate_mapping_table_in_model(
    db, model_id: UUID, mapping_table_id: UUID
) -> None:
    """user_mapping rules must point at a table registered on the same model.

    This closes the door on a modeler smuggling in a table from another
    model (or another tenant schema) as a stealth data-exfil surface.
    """
    table = await load_scoped_record(
        db, ModelTable, mapping_table_id, model_id=model_id
    )
    if table is None:
        raise HTTPException(
            status_code=400,
            detail="mapping_table_id must reference a table on this model",
        )


async def _validate_mapping_columns(
    db, mapping_table_id: UUID | None,
    mapping_user_column: str | None,
    mapping_value_column: str | None,
) -> None:
    """Bug-5207: verify mapping_user_column and mapping_value_column exist
    on the mapping table. Without this, a modeler could reference a
    nonexistent column, producing a runtime SQL error on every matched query.
    """
    if mapping_table_id is None:
        return
    cols_to_check = []
    if mapping_user_column:
        cols_to_check.append(mapping_user_column)
    if mapping_value_column:
        cols_to_check.append(mapping_value_column)
    if not cols_to_check:
        return
    result = await db.execute(
        select(ModelColumn.column_name).where(
            ModelColumn.model_table_id == mapping_table_id,
            ModelColumn.column_name.in_(cols_to_check),
        )
    )
    found = set(result.scalars().all())
    missing = [c for c in cols_to_check if c not in found]
    if missing:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Mapping column(s) {', '.join(repr(c) for c in missing)} "
                f"not found on the mapping table."
            ),
        )


async def _validate_dimension_path_exists(
    db, model_id: UUID, dimension_path: str
) -> None:
    """Bug-5206: verify the declared protected dimension exists in the model.

    The dimension_path's last segment is the column name used at query time.
    We check that a dimension with a matching name exists in this model.
    """
    dim_name = dimension_path.rsplit(".", 1)[-1]
    result = await db.execute(
        select(Dimension.id).where(
            Dimension.model_id == model_id,
            Dimension.name == dim_name,
        )
    )
    if result.scalar_one_or_none() is None:
        raise HTTPException(
            status_code=400,
            detail=(
                f"dimension_path {dimension_path!r} does not match any "
                f"dimension in this model (looked for dimension named "
                f"{dim_name!r})."
            ),
        )


def _redact_rule_field(value):
    """Render a rule field for the audit before/after record without dumping
    raw predicate values (F-007-05).

    The predicate EXPRESSION is a policy shape, not a secret, so it is kept
    verbatim (compliance needs "France -> Germany"). Everything else is
    stringified; ``None`` stays ``None`` so an added/removed field is visible.
    """
    if value is None:
        return None
    if isinstance(value, (list, tuple)):
        return [str(v) for v in value]
    return str(value)


async def _validate_predicate_compiles(db, model_id: UUID, predicate_expression: str | None, dimension_path: str) -> None:
    """Validate the DSL and its declared dimension through the serving compiler."""
    try:
        await validate_declared_role_predicate(db, model_id, dimension_path, predicate_expression)
    except RowSecurityDimensionError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RowSecurityCompileError as exc:
        raise HTTPException(
            status_code=422,
            detail=(
                "row-security predicate is not a valid expression: "
                f"{exc}. Use the restricted DSL (dimension_equals, in, "
                "and, or, not) with single-quoted string values."
            ),
        )


async def _validate_rule_predicate(db, model: Model, definition: RowSecurityRuleCreate) -> None:
    """Check new, edited or re-enabled predicates against the serving definition."""
    try:
        snapshot = await load_deployed_snapshot(
            db, model, family="dimensions", error_cls=DeployedMetadataInvalidError,
        )
    except DeployedMetadataInvalidError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": exc.error_code, "message": str(exc)},
        ) from exc
    if snapshot is None:
        await _validate_predicate_compiles(
            db, model.id, definition.predicate_expression, definition.dimension_path,
        )
        return

    try:
        await validate_snapshot_row_security(
            snapshot, db, project_id=model.project_id,
            rules=[{
                "id": definition.name,
                "rule_type": definition.rule_type,
                "dimension_path": definition.dimension_path,
                "predicate_expression": definition.predicate_expression,
            }],
        )
    except SnapshotSchemaError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Row security does not fit the deployed model. {exc}",
        ) from exc


# ---------------------------------------------------------------------------
# List / get
# ---------------------------------------------------------------------------


@router.get("", response_model=list[RowSecurityRuleResponse])
async def list_rules(
    project_id: UUID,
    model_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
    _: None = require_role("modeler"),
) -> list[RowSecurityRuleResponse]:
    # Bug-7807 [SECURITY]: row-security rule definitions disclose the tenant's
    # access-control policy — predicate_expression, applies_to_roles, and
    # attribute_claim_name reveal exactly who is restricted from what. A plain
    # viewer must not read them. Read is raised to modeler to match every
    # write/simulate route on these rules, which already require modeler.
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        result = await db.execute(
            select(RowSecurityRule)
            .where(RowSecurityRule.model_id == model_id)
            .order_by(RowSecurityRule.created_at.asc())
        )
        return [
            RowSecurityRuleResponse.model_validate(r) for r in result.scalars().all()
        ]


@router.get("/{rule_id}", response_model=RowSecurityRuleResponse)
async def get_rule(
    project_id: UUID,
    model_id: UUID,
    rule_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
    _: None = require_role("modeler"),
) -> RowSecurityRuleResponse:
    # Bug-7807 [SECURITY]: see list_rules — a single rule's predicate and
    # applies_to_roles are the same access-control disclosure, so GET is
    # gated at modeler, not viewer.
    async for db in get_tenant_db(current_user.tenant_id):
        _, rule = await _get_scoped_rule(db, project_id, model_id, rule_id)
        return RowSecurityRuleResponse.model_validate(rule)


# ---------------------------------------------------------------------------
# Create / update / delete
# ---------------------------------------------------------------------------


@router.post(
    "",
    response_model=RowSecurityRuleResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[require_role("modeler")],
)
async def create_rule(
    project_id: UUID,
    model_id: UUID,
    body: RowSecurityRuleCreate,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> RowSecurityRuleResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await acquire_model_definition_lock(db, model_id)  # Bug-7982 cross-family lock

        if body.rule_type == "user_mapping":
            await _validate_dimension_path_exists(db, model_id, body.dimension_path)
            await _validate_mapping_table_in_model(
                db, model_id, body.mapping_table_id
            )
            # Bug-5207: validate mapping columns exist on the mapping table.
            await _validate_mapping_columns(
                db, body.mapping_table_id,
                body.mapping_user_column, body.mapping_value_column,
            )
        else:  # role_predicate
            # Scope was checked before waiting for a concurrent deploy.
            model = await load_scoped_record(
                db, Model, model_id, project_id=project_id, populate_existing=True
            )
            if model is None:
                raise model_not_found()
            await _validate_rule_predicate(db, model, body)

        rule = RowSecurityRule(
            model_id=model_id,
            name=body.name,
            dimension_path=body.dimension_path,
            rule_type=body.rule_type,
            predicate_expression=body.predicate_expression,
            applies_to_roles=body.applies_to_roles,
            mapping_table_id=body.mapping_table_id,
            mapping_user_column=body.mapping_user_column,
            mapping_value_column=body.mapping_value_column,
            is_enabled=body.is_enabled,
            attribute_source=body.attribute_source,
            attribute_claim_name=body.attribute_claim_name,
        )
        db.add(rule)
        try:
            await db.flush()
            # F-007-05: fail-closed audit before commit — a create whose audit
            # cannot be persisted rolls the mutation back rather than losing the
            # only durable record of who granted an access rule.
            await audit_required(
                db, action="security.rule_create", severity="critical",
                actor_email=current_user.email,
                target_type="row_security_rule", target_id=rule.id,
                target_name=rule.name,
                detail={"rule_type": rule.rule_type, "dimension": rule.dimension_path},
            )
            await bump_security_epoch(db, model_id)
            await db.commit()
            await emit_webhook(current_user.tenant_id, "security.rule_create", {
                "rule_id": str(rule.id),
                "name": rule.name,
                "model_id": str(model_id),
                "actor": current_user.email,
            })
        except IntegrityError as exc:
            await db.rollback()
            if "uq_row_security_rules_model_name" in str(getattr(exc, "orig", exc)):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"A row-security rule named {body.name!r} already exists for this model",
                )
            # Bug-10325: any other constraint is a malformed rule, not a name clash.
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="The row-security rule does not match its rule type's required fields.",
            )
        await db.refresh(rule)
        return RowSecurityRuleResponse.model_validate(rule)


@router.patch(
    "/{rule_id}",
    response_model=RowSecurityRuleResponse,
    dependencies=[require_role("modeler")],
)
async def update_rule(
    project_id: UUID,
    model_id: UUID,
    rule_id: UUID,
    body: RowSecurityRuleUpdate,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> RowSecurityRuleResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        # Read-modify-write: the rule (write target) must be read UNDER the lock so
        # a concurrent revert/writer cannot make this operate on stale rule state
        # (Bug-7980 mixed-time-state). _get_scoped_rule also enforces ownership.
        await acquire_model_definition_lock(db, model_id)  # Bug-7982 cross-family lock
        model, rule = await _get_scoped_rule(db, project_id, model_id, rule_id)

        updates = body.model_dump(exclude_unset=True)
        # A PATCH has to satisfy the same complete rule contract as creation.
        # Validate under the definition lock, before changing the stored row;
        # explicit null is a value, not an omitted field (Bug-10570).
        effective = {name: getattr(rule, name) for name in RowSecurityRuleCreate.model_fields}
        effective.update(updates)
        try:
            definition = RowSecurityRuleCreate.model_validate(effective)
        except ValidationError as exc:
            errors = exc.errors(include_url=False, include_context=False)
            for error in errors:
                error["loc"] = ("body", *error["loc"])
            raise RequestValidationError(errors, body=updates) from exc
        updates = {name: getattr(definition, name) for name in updates}

        if rule.rule_type == "role_predicate" and (
            definition.is_enabled
            or updates.get("predicate_expression", rule.predicate_expression) != rule.predicate_expression
            or updates.get("dimension_path", rule.dimension_path) != rule.dimension_path
        ):
            await _validate_rule_predicate(db, model, definition)

        # Bug-5207: validate mapping columns on update if they are being changed.
        if rule.rule_type == "user_mapping":
            if "dimension_path" in updates:
                await _validate_dimension_path_exists(db, model_id, updates["dimension_path"])
            eff_table = updates.get("mapping_table_id", rule.mapping_table_id)
            if "mapping_table_id" in updates:
                await _validate_mapping_table_in_model(db, model_id, eff_table)
            eff_user_col = updates.get("mapping_user_column", rule.mapping_user_column)
            eff_val_col = updates.get("mapping_value_column", rule.mapping_value_column)
            if any(k in updates for k in ("mapping_table_id", "mapping_user_column", "mapping_value_column")):
                await _validate_mapping_columns(db, eff_table, eff_user_col, eff_val_col)

        # F-007-05: capture the redacted before-state so the update audit is
        # reconstructive (who changed what). Policy fields (predicate, roles,
        # mapping) are the security-relevant surface; values are recorded as
        # identity/shape markers, not raw secrets.
        _audited_fields = (
            "dimension_path", "predicate_expression", "applies_to_roles",
            "is_enabled", "attribute_source", "attribute_claim_name",
            "mapping_table_id", "mapping_user_column", "mapping_value_column",
        )
        _changed = [f for f in _audited_fields if f in updates]
        _before = {f: _redact_rule_field(getattr(rule, f, None)) for f in _changed}

        # rule_type is immutable — switching shapes would leave the row
        # violating the shape invariant until every field was updated in
        # the same request. The update schema omits it for this reason.
        for k, v in updates.items():
            setattr(rule, k, v)

        _after = {f: _redact_rule_field(getattr(rule, f, None)) for f in _changed}

        try:
            # Bug-10480: flush the rule first so a constraint violation surfaces
            # here as an IntegrityError (409), not wrapped by the audit write's
            # own flush as a 500 AuditWriteError — as Bug-10325 did for create.
            await db.flush()
            # F-007-05: durable, fail-closed update audit BEFORE commit so the
            # mutation and its evidence commit atomically (regression of Bug-7052 —
            # create/delete were audited but update silently committed).
            await audit_required(
                db, action="security.rule_update", severity="critical",
                actor_email=current_user.email,
                target_type="row_security_rule", target_id=rule.id,
                target_name=rule.name,
                detail={
                    "rule_type": rule.rule_type,
                    "dimension": rule.dimension_path,
                    "changed_fields": _changed,
                    "before": _before,
                    "after": _after,
                },
            )
            await bump_security_epoch(db, model_id)
            await db.commit()
            await emit_webhook(current_user.tenant_id, "security.rule_update", {
                "rule_id": str(rule.id),
                "name": rule.name,
                "model_id": str(model_id),
                "changed_fields": _changed,
                "actor": current_user.email,
            })
        except IntegrityError as exc:
            await db.rollback()
            if "uq_row_security_rules_model_name" in str(getattr(exc, "orig", exc)):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"A row-security rule named {definition.name!r} already exists for this model",
                ) from exc
            raise
        await db.refresh(rule)
        return RowSecurityRuleResponse.model_validate(rule)


@router.delete(
    "/{rule_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[require_role("modeler")],
)
async def delete_rule(
    project_id: UUID,
    model_id: UUID,
    rule_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> None:
    async for db in get_tenant_db(current_user.tenant_id):
        # Read-modify-write: the rule (write target) must be read UNDER the lock so
        # a concurrent revert/writer cannot make this operate on stale rule state
        # (Bug-7980 mixed-time-state). _get_scoped_rule also enforces ownership.
        await acquire_model_definition_lock(db, model_id)  # Bug-7982 cross-family lock
        _, rule = await _get_scoped_rule(db, project_id, model_id, rule_id)
        rule_name = rule.name
        _rule_type = rule.rule_type
        _dimension = rule.dimension_path
        await db.delete(rule)
        # F-007-05: fail-closed audit in the SAME transaction, BEFORE commit, so
        # the delete and its evidence are atomic (an audit-store failure rolls
        # the delete back rather than dropping a rule with no record of who).
        await audit_required(
            db, action="security.rule_delete", severity="critical",
            actor_email=current_user.email,
            target_type="row_security_rule", target_id=rule_id,
            target_name=rule_name,
            detail={"rule_type": _rule_type, "dimension": _dimension},
        )
        await bump_security_epoch(db, model_id)
        await db.commit()
        await emit_webhook(current_user.tenant_id, "security.rule_delete", {
            "rule_id": str(rule_id),
            "name": rule_name,
            "model_id": str(model_id),
            "actor": current_user.email,
        })
        return None


# ---------------------------------------------------------------------------
# Simulate-as-user
# ---------------------------------------------------------------------------


def _valid_rule_uuids(active_rule_ids) -> list[UUID]:
    """Convert active rule ids to UUIDs, dropping non-UUID sentinels.

    The fail-closed coverage path (F-007-01) uses a synthetic
    ``"__deny_all__"`` rule id that is not a real rule row, so it cannot be
    a ``uuid.UUID`` — filter it out of ``active_rule_ids`` (the deny is still
    reflected in ``compiled_predicate``).
    """
    out: list[UUID] = []
    for r in active_rule_ids or ():
        try:
            out.append(UUID(str(r)))
        except (TypeError, ValueError):
            continue
    return out


async def _run_probe_as_principal(
    *,
    model_id: UUID,
    probe_query: str,
    persona_id: UUID | None,
    principal: Principal | None,
    bearer: str,
) -> dict:
    """Execute *probe_query* through the query router.

    F-007-02: routes through the query-router ``/execute`` endpoint with the
    admin-gated ``X-Tessallite-Simulate-*`` headers, so the real enforcement
    spine (bind -> route -> RLS inject -> source execution) runs for the
    hypothetical subject. For authenticated-caller probes the bearer supplies
    the subject and the router runs its normal authenticated execution path.
    """
    import httpx as _httpx
    from shared.config.bootstrap import system_snapshot_get
    from shared.config.settings import get_settings
    from shared.middleware.internal_bypass import internal_request_headers

    _settings = get_settings()
    url = f"{_settings.QUERY_ROUTER_URL}/api/v1/execute"
    # Bug-13236: the router waits on the source; end this task's read-only
    # metadata transactions first so they hold no locks meanwhile.
    await release_task_sessions()
    headers = {"Authorization": f"Bearer {bearer}", **internal_request_headers()}
    if principal is not None:
        headers.update({
            "X-Tessallite-Simulate-Principal": principal.user_identity,
            "X-Tessallite-Simulate-Roles": ",".join(sorted(principal.roles)),
            "X-Tessallite-Simulate-Groups": ",".join(sorted(principal.groups)),
            "X-Tessallite-Simulate-Claims": ";".join(
                f"{k}={v}" for k, v in (principal.claims or {}).items()
            ),
        })
    payload: dict = {
        "model_id": str(model_id),
        "raw_query": probe_query,
        "protocol": "jdbc",
        "client_kind": "maintenance",
    }
    if persona_id is not None:
        payload["persona_id"] = str(persona_id)
    async with _httpx.AsyncClient(timeout=system_snapshot_get("row_security.simulation_timeout_seconds")) as client:
        resp = await client.post(url, json=payload, headers=headers)
    if resp.status_code >= 400:
        try:
            detail = resp.json().get("detail")
        except Exception:
            detail = None
        raise HTTPException(
            status_code=resp.status_code if resp.status_code < 500 else 502,
            detail=(
                "Row-security simulation probe failed: "
                f"{detail or resp.text or f'HTTP {resp.status_code}'}"
            ),
        )
    return resp.json()


@router.post(
    "/simulate",
    response_model=RowSecuritySimulateResponse,
    dependencies=[require_role("modeler")],
)
async def simulate_as_user(
    project_id: UUID,
    model_id: UUID,
    body: RowSecuritySimulateRequest,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> RowSecuritySimulateResponse:
    """Simulate row security for a hypothetical subject or the authenticated caller.

    Two levels of fidelity:

    * Compiled preview (any modeller): the canonical WHERE fragment from
      :func:`shared.security.compile_row_security`, which also compiles the
      predicate used at runtime. The query router renders it for execution.
    * Real-result simulation (F-007-02, admin only): when ``probe_query`` is
      supplied and the caller holds an admin role, the probe is EXECUTED as the
      simulated principal through the query-router's enforcement spine, and the
      response carries the rows that principal would actually see — the only
      thing that proves what a France manager gets, across route/dialect/CLS.
    """
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        if body.use_authenticated_caller:
            principal = Principal.from_current_user(current_user)
        else:
            assert body.user_identity is not None  # Validated by the request schema.
            principal = Principal(
                user_identity=body.user_identity,
                roles=frozenset(body.roles),
                groups=frozenset(body.groups),
                claims=dict(body.claims),
            )
        response = RowSecuritySimulateResponse(
            user_identity=principal.user_identity,
            roles=sorted(principal.roles) if body.use_authenticated_caller else body.roles,
            active_rule_ids=[],
            compiled_predicate=None,
        )

        # F-007-02: real-result simulation is admin-gated to match the
        # query-router simulate-as boundary (only system_admin / tenant_admin
        # may impersonate an arbitrary principal). A non-admin modeller who
        # asks for a probe gets a clear 403, never a silent compiled-only
        # response that could be mistaken for a real result.
        if body.probe_query and body.probe_query.strip():
            if not is_human_tenant_admin_or_system_admin(current_user):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=(
                        "Real-result row-security simulation (probe_query) "
                        "requires an admin role (system_admin or tenant_admin). "
                        "The compiled-predicate preview is available to modellers."
                    ),
                )
            bearer = getattr(current_user, "raw_token", None)
            if not bearer:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(
                        "Cannot run a row-security probe without the caller's "
                        "bearer token."
                    ),
                )
            result = await _run_probe_as_principal(
                model_id=model_id,
                probe_query=body.probe_query,
                persona_id=body.persona_id,
                principal=None if body.use_authenticated_caller else principal,
                bearer=bearer,
            )
            columns = list(result.get("columns") or [])
            raw_rows = result.get("rows") or []
            rows = [[row.get(c) for c in columns] for row in raw_rows]
            binding = result.get("row_security_simulation")
            response.active_rule_ids = _valid_rule_uuids(result.get("security_rules_applied"))
            response.predicate_available = binding is not None
            if binding is not None:
                response.compiled_predicate = binding["compiled_predicate"]
                response.applied_rules = binding["applied_rules"]
            response.executed = True
            response.route_type = result.get("route_type")
            response.columns = columns
            response.rows = rows
            response.row_count = len(rows)
            return response

        # This explicitly model-wide inspection includes draft rules. A probe
        # takes the separate path above and reports only its actual binding.
        connector, response.connector_note = await _resolve_model_connector(db, model_id)
        try:
            compiled = await compile_row_security(model_id, principal, db, connector=connector)
        except RowSecurityCompileError as exc:
            raise HTTPException(
                status_code=400,
                detail=f"Row-security compilation failed: {exc}",
            ) from exc
        if compiled is not None:
            response.active_rule_ids = _valid_rule_uuids(compiled.active_rule_ids)
            response.compiled_predicate = compiled.sql_expression
            response.applied_rules = [dict(rule) for rule in compiled.applied_rules]
        if not body.use_authenticated_caller:
            await record_impersonation(
                db, actor=current_user, model_id=model_id, project_id=project_id,
                principal=principal, persona_id=None, operation="row_policy_preview",
            )
        return response
