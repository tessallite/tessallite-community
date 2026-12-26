"""Resolve catalog-qualified grouping fields through deployed shared bindings."""
from __future__ import annotations

import dataclasses
import uuid as _owner_uuid
from typing import Any

import sqlalchemy as _owner_sqlalchemy
import sqlglot
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

import shared.auth.project_access as _owner_auth_project_access
import shared.db.models as _owner_db_models
import src.ir.logical_query as _owner_ir_logical_query
import src.security.persona_gate as _owner_security_persona_gate
import src.semantic.snapshot_resolver as _owner_semantic_snapshot_resolver
from shared.auth.middleware import CurrentUser
from shared.db.models import Model
from src.api.query_contracts import DeployedSnapshotConflict, ExecuteRequest
from src.ir.logical_query import LogicalQuery, SemanticBindingError


async def _resolve_qualified_grouping(
    body: ExecuteRequest, logical_query: LogicalQuery, db: AsyncSession, *, tenant_id: str,
    current_user: CurrentUser, persona: Any | None, service_scope_verified: bool,
) -> tuple[str, str, set[str]] | None:
    """Map one catalog-qualified field through its deployed shared binding."""
    parsed_sql = getattr(logical_query, "raw_query", body.raw_query)
    if "__" not in parsed_sql:
        return None
    from sqlglot import exp
    from sqlglot.optimizer.scope import build_scope
    from shared.catalog_naming import build_catalog_name, split_qualified_field

    try:
        statement = _owner_ir_logical_query.raw_query_statement(logical_query)
    except sqlglot.errors.ParseError:
        return None  # The normal parser owns syntax errors.
    if not isinstance(statement, exp.Select):
        return None
    # A FROM relation or alias is ordinary SQL, even when its JDBC spelling
    # contains '__'. The normal binder validates ownership using relation_aliases;
    # a transport mapping does not add a name to the SQL FROM namespace.
    scope = build_scope(statement)
    if scope is None:
        return None
    try:
        local_relations = {name.casefold() for name in scope.selected_sources}
    except sqlglot.errors.OptimizeError:
        return None  # The normal binder owns invalid FROM scopes.
    # Parentheses only group: a qualified field in them is still that field.
    qualified = [
        (index, column) for index, column in (
            (index, (item.this if isinstance(item, exp.Alias) else item).unnest())
            for index, item in enumerate(statement.expressions))
        if isinstance(column, exp.Column) and column.table and "__" in column.table
        and column.table.casefold() not in local_relations
    ]
    if not qualified:
        return None
    if len(qualified) != 1:
        raise HTTPException(status_code=422, detail={"message": "Use one qualified grouping field per composed query", "error_type": "composed_query_unsupported"})
    index, column = qualified[0]
    catalog, local_name = split_qualified_field(f"{column.table}.{column.name}")
    root_model = await db.get(Model, _owner_uuid.UUID(str(body.model_id)))
    if root_model is None:
        return None
    model_rows = (await db.execute(
        _owner_sqlalchemy.select(Model, _owner_db_models.Project).join(_owner_db_models.Project, Model.project_id == _owner_db_models.Project.id)
        .where(Model.project_id == root_model.project_id)
    )).all()
    unknown_catalog = {
        "message": "The qualified model catalog is unknown or ambiguous in this project",
        "error_type": "composed_query_unsupported",
    }
    matches = [model for model, project in model_rows if
               build_catalog_name(tenant_id, project.slug, model.slug).casefold() == catalog.casefold()]
    if len(matches) != 1:
        raise HTTPException(status_code=422, detail=unknown_catalog)
    qualified_model = matches[0]
    qualified_model_id = str(qualified_model.id)
    is_home = qualified_model.id == root_model.id
    if not is_home:
        try:
            await _owner_auth_project_access.ensure_project_model_access(
                db, current_user, project_id=qualified_model.project_id, model_id=qualified_model.id,
                min_role="viewer", service_scope_verified=service_scope_verified,
            )
        except HTTPException as exc:
            if exc.status_code != 403:
                raise
            raise HTTPException(status_code=422, detail=unknown_catalog) from exc
        chosen_personas = {
            key.strip().casefold(): choice for key, choice in (body.model_personas or {}).items()
        }
        persona = await _owner_security_persona_gate.resolve_execution_persona(
            db, current_user=current_user, model_id=qualified_model_id,
            requested_persona_id=chosen_personas.get(qualified_model_id.casefold()),
        )
    group = statement.args.get("group")
    if group is None or not any(
        isinstance(item, exp.Column) and item.table.casefold() == catalog.casefold()
        and item.name.casefold() == local_name.casefold()
        for item in group.expressions
    ):
        raise HTTPException(status_code=422, detail={"message": "The qualified field must appear in GROUP BY", "error_type": "composed_query_unsupported"})
    local_grouping = LogicalQuery(
        model_id=qualified_model_id, protocol=body.protocol, raw_query="",
        requested_measures=[], requested_dimensions=[local_name], filters=[], grain=[local_name],
        order_by=[], limit=None, offset=None, query_fingerprint="",
    )
    local_grouping.requested_fact_group_hint = body.requested_group_for(qualified_model_id)
    unavailable = {
        "message": "The qualified field is unavailable in the current model scope",
        "error_type": "composed_query_unsupported",
    }
    try:
        bound = await _owner_security_persona_gate.bind_query_with_persona_surface(
            local_grouping, db, persona=persona, defer_fact_group_selection=True,
        )
    except _owner_ir_logical_query.DeployedSnapshotUnavailableError as exc:
        raise DeployedSnapshotConflict(str(exc)) from exc
    except _owner_ir_logical_query.ModelNotDeployedError as exc:
        raise HTTPException(status_code=409, detail="The qualified model is not deployed") from exc
    except SemanticBindingError as exc:
        raise HTTPException(status_code=422, detail=unavailable) from exc
    if len(bound.resolved_dimensions) != 1:
        raise HTTPException(status_code=422, detail=unavailable)
    shape = bound.deployed_shape
    root_shape = shape if is_home else await _owner_semantic_snapshot_resolver.resolve_deployed_shape(root_model, db)
    if shape is None or root_shape is None:
        raise DeployedSnapshotConflict()
    dimension_id = str(bound.resolved_dimensions[0].id)
    bindings = [
        (binding_id, binding) for binding_id, binding in shape.conformed_bindings_by_id.items()
        if str(binding.get("dimension_id")) == dimension_id
    ]
    conformed_ids = {str(binding.get("conformed_dimension_id")) for _, binding in bindings}
    if len(conformed_ids) != 1:
        raise HTTPException(status_code=422, detail={"message": "The qualified field has no unique stored shared-dimension binding", "error_type": "composed_query_unsupported"})
    conformed_id = next(iter(conformed_ids))
    identities = [identity for identity in root_shape.conformed_dimensions
                  if str(identity.get("id")) == conformed_id]
    if len(identities) != 1:
        raise HTTPException(status_code=422, detail={"message": "The qualified field's shared dimension is unavailable to the home model", "error_type": "composed_query_unsupported"})
    shared_name = str(identities[0]["name"])
    logical_query.requested_dimensions = [
        shared_name if name.casefold() == local_name.casefold() else name
        for name in logical_query.requested_dimensions
    ]
    logical_query.grain = [
        shared_name if name.casefold() == local_name.casefold() else name
        for name in logical_query.grain
    ]
    expression = logical_query.select_expressions[index]
    logical_query.select_expressions[index] = dataclasses.replace(
        expression, inner_column=shared_name,
        alias=expression.alias or local_name,
    )
    return qualified_model_id, conformed_id, {key for key, _ in bindings}
