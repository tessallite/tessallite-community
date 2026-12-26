"""
User-defined attribute CRUD and validation routes.
"""
from __future__ import annotations

from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import delete, or_, select, update
from sqlalchemy.exc import IntegrityError

from shared.auth.project_access import load_scoped_record
from shared.connector_qualify import CONNECTOR_TO_SQLGLOT_DIALECT, is_date_anchor_type
from shared.db.models import (
    Dimension,
    Measure,
    ModelColumn,
    ModelTable,
    UserDefinedAttribute,
    UserDefinedAttributeColumnRef,
)
from shared.db.session import get_tenant_db
from shared.schemas.connection_type import normalize_connection_type
from shared.schemas.pydantic_models import (
    UserDefinedAttributeCreate,
    UserDefinedAttributeFunctionOption,
    UserDefinedAttributeLiveValidationResult,
    UserDefinedAttributeResponse,
    UserDefinedAttributeUpdate,
    UserDefinedAttributeValidateRequest,
    UserDefinedAttributeValidateResponse,
)
from src.api._column_helpers import (
    discover_model_table_columns,
    discovery_connection_revision,
    lock_discovery_connections,
    registered_table_connection_type,
)
from src.api._model_lock import acquire_model_definition_lock
from src.auth.forwarding import forward_user_token
from src.auth.middleware import CurrentUser, forbid_embed_user
from src.auth.rbac import require_role
from src.api._scope import ensure_model_in_project
from src.api._uda_refs import (
    assert_uda_deletable,
    assert_uda_not_default_date,
    uda_dependents,
)
from shared.semantic.model_validator import measure_attribute_type_error
from shared.semantic.uda_validation import (
    ALLOWED_OUTPUT_TYPES,
    ProposedAttribute,
    UdaNameConflict,
    UdaValidationResult,
    check_uda_name,
    operand_types_match_source,
    probe_uda_expression,
    uda_function_catalog,
    validate_uda_expression,
)

router = APIRouter(
    prefix="/projects/{project_id}/models/{model_id}/tables/{table_id}/user-defined-attributes",
    tags=["user-defined-attributes"],
)

async def _sync_description(db, attr: UserDefinedAttribute, description: str | None) -> None:
    """Copy a calculated field's new description to the dimensions and
    measures made from it whose description is empty or still the old one."""
    for entity in (Dimension, Measure):
        await db.execute(
            update(entity)
            .where(
                entity.user_defined_attribute_id == attr.id,
                or_(
                    entity.description.is_(None),
                    entity.description == "",
                    entity.description == attr.description,
                ),
            )
            .values(description=description)
        )


def _normalize_output_type(raw_type: str) -> str:
    normalized = (raw_type or "").strip().lower()
    if normalized not in ALLOWED_OUTPUT_TYPES:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="output_data_type must be one of: varchar, integer, numeric, date",
        )
    return normalized


async def _get_table_or_404(
    db,
    *,
    project_id: UUID,
    model_id: UUID,
    table_id: UUID,
) -> ModelTable:
    await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
    return await _load_table_or_404(db, model_id=model_id, table_id=table_id)


async def _load_table_or_404(db, *, model_id: UUID, table_id: UUID) -> ModelTable:
    """The table of a model already proven to be in the project. A writer
    calls this after the model lock, so it reads the current definition."""
    table = await load_scoped_record(db, ModelTable, table_id, model_id=model_id)
    if table is None:
        raise HTTPException(status_code=404, detail="Model table not found")
    return table


async def _table_columns_by_name(db, table_id: UUID) -> dict[str, ModelColumn]:
    result = await db.execute(
        select(ModelColumn).where(ModelColumn.model_table_id == table_id)
    )
    return {c.column_name: c for c in result.scalars().all()}


async def _build_response(db, attr: UserDefinedAttribute) -> UserDefinedAttributeResponse:
    result = await db.execute(
        select(ModelColumn.column_name)
        .join(
            UserDefinedAttributeColumnRef,
            UserDefinedAttributeColumnRef.column_id == ModelColumn.id,
        )
        .where(UserDefinedAttributeColumnRef.attribute_id == attr.id)
        .order_by(ModelColumn.column_name)
    )
    referenced = [row[0] for row in result.fetchall()]
    return UserDefinedAttributeResponse(
        id=attr.id,
        table_id=attr.table_id,
        model_id=attr.model_id,
        name=attr.name,
        expression=attr.expression,
        output_data_type=attr.output_data_type,
        description=attr.description,
        validated=attr.validated,
        validation_error=attr.validation_error,
        is_generated=attr.is_generated,
        referenced_columns=referenced,
        created_at=attr.created_at,
        updated_at=attr.updated_at,
    )


async def _replace_refs(db, attribute_id: UUID, column_ids: list[UUID]) -> None:
    await db.execute(
        delete(UserDefinedAttributeColumnRef).where(
            UserDefinedAttributeColumnRef.attribute_id == attribute_id
        )
    )
    for col_id in column_ids:
        db.add(
            UserDefinedAttributeColumnRef(
                attribute_id=attribute_id,
                column_id=col_id,
            )
        )


async def _transitive_uda_dependents(
    db, *, table_id: UUID, name: str, exclude_id: UUID
) -> list[str]:
    """Names of every same-table UDA that transitively uses ``name``."""
    seen = {name.lower()}
    pending = [name]
    ordered: list[str] = []
    while pending:
        next_pending: list[str] = []
        for source_name in pending:
            for dependent in await uda_dependents(
                db,
                table_id=table_id,
                name=source_name,
                exclude_id=exclude_id,
            ):
                key = dependent.lower()
                if key not in seen:
                    seen.add(key)
                    ordered.append(dependent)
                    next_pending.append(dependent)
        pending = next_pending
    return ordered


async def _validate_expression_for_table(
    *,
    db,
    table: ModelTable,
    expression: str,
    attribute_id: UUID | None = None,
    new_name: str | None = None,
) -> UdaValidationResult:
    return await _run_for_table(
        validate_uda_expression, db=db, table=table, expression=expression,
        attribute_id=attribute_id, new_name=new_name,
    )


async def _check_name_for_table(
    *,
    db,
    table: ModelTable,
    expression: str,
    attribute_id: UUID,
    new_name: str,
) -> None:
    """Refuse a rename that collides, without revalidating the expression."""
    await _run_for_table(
        check_uda_name, db=db, table=table, expression=expression,
        attribute_id=attribute_id, new_name=new_name,
    )


async def _run_for_table(check, *, db, table: ModelTable, expression: str, attribute_id, new_name):
    columns_by_name = await _table_columns_by_name(db, table.id)
    siblings = (
        await db.execute(
            select(UserDefinedAttribute).where(UserDefinedAttribute.table_id == table.id)
        )
    ).scalars().all()
    proposed = ProposedAttribute(
        id=attribute_id, table_id=table.id, expression=expression, name=new_name,
    )
    try:
        return check(
            proposed, table=table, siblings=siblings, columns_by_name=columns_by_name,
        )
    except UdaNameConflict as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc


@router.get(
    "/function-catalog",
    response_model=list[UserDefinedAttributeFunctionOption],
)
async def list_user_defined_attribute_function_catalog(
    project_id: UUID,
    model_id: UUID,
    table_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
    _: None = require_role("modeler"),
) -> list[UserDefinedAttributeFunctionOption]:
    async for db in get_tenant_db(current_user.tenant_id):
        table = await _get_table_or_404(
            db,
            project_id=project_id,
            model_id=model_id,
            table_id=table_id,
        )
        connector = await registered_table_connection_type(db, table, project_id=project_id)
        dialect = CONNECTOR_TO_SQLGLOT_DIALECT.get(normalize_connection_type(connector))
        return uda_function_catalog(dialect) if dialect else []


@router.post(
    "",
    response_model=UserDefinedAttributeResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[require_role("modeler")],
)
async def create_user_defined_attribute(
    project_id: UUID,
    model_id: UUID,
    table_id: UUID,
    body: UserDefinedAttributeCreate,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> UserDefinedAttributeResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await acquire_model_definition_lock(db, model_id)
        table = await _load_table_or_404(db, model_id=model_id, table_id=table_id)
        output_data_type = _normalize_output_type(body.output_data_type)
        validation = await _validate_expression_for_table(
            db=db,
            table=table,
            expression=body.expression,
            new_name=body.name,
        )
        if validation.depends_on_invalid_attribute:
            await _require_source_proof(
                db, table=table, validation=validation, project_id=project_id,
                current_user=current_user, output_data_type=output_data_type, discovered={},
            )

        attr = UserDefinedAttribute(
            model_id=model_id,
            table_id=table_id,
            name=body.name,
            expression=validation.canonical_expression or body.expression,
            output_data_type=output_data_type,
            description=body.description,
            validated=True,
            validation_error=None,
            # User-editor UDAs are never generator output.
            is_generated=False,
        )
        db.add(attr)
        try:
            await db.flush()
            await _replace_refs(db, attr.id, validation.referenced_column_ids)
            await db.commit()
        except IntegrityError:
            await db.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"User-defined attribute '{body.name}' already exists for this table",
            )
        await db.refresh(attr)
        return await _build_response(db, attr)


@router.get("", response_model=list[UserDefinedAttributeResponse])
async def list_user_defined_attributes(
    project_id: UUID,
    model_id: UUID,
    table_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
    _: None = require_role("modeler"),
) -> list[UserDefinedAttributeResponse]:
    async for db in get_tenant_db(current_user.tenant_id):
        await _get_table_or_404(
            db,
            project_id=project_id,
            model_id=model_id,
            table_id=table_id,
        )
        result = await db.execute(
            select(UserDefinedAttribute)
            .where(
                UserDefinedAttribute.model_id == model_id,
                UserDefinedAttribute.table_id == table_id,
            )
            .order_by(UserDefinedAttribute.name)
        )
        attrs = result.scalars().all()
        return [await _build_response(db, a) for a in attrs]


@router.get("/{attr_id}", response_model=UserDefinedAttributeResponse)
async def get_user_defined_attribute(
    project_id: UUID,
    model_id: UUID,
    table_id: UUID,
    attr_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
    _: None = require_role("modeler"),
) -> UserDefinedAttributeResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await _get_table_or_404(
            db,
            project_id=project_id,
            model_id=model_id,
            table_id=table_id,
        )
        attr = await load_scoped_record(db, UserDefinedAttribute, attr_id, model_id=model_id, table_id=table_id)
        if attr is None:
            raise HTTPException(status_code=404, detail="User-defined attribute not found")
        return await _build_response(db, attr)


@router.put(
    "/{attr_id}",
    response_model=UserDefinedAttributeResponse,
    dependencies=[require_role("modeler")],
)
async def update_user_defined_attribute(
    project_id: UUID,
    model_id: UUID,
    table_id: UUID,
    attr_id: UUID,
    body: UserDefinedAttributeUpdate,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> UserDefinedAttributeResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await acquire_model_definition_lock(db, model_id)
        table = await _load_table_or_404(db, model_id=model_id, table_id=table_id)
        attr = await load_scoped_record(db, UserDefinedAttribute, attr_id, model_id=model_id, table_id=table_id)
        if attr is None:
            raise HTTPException(status_code=404, detail="User-defined attribute not found")

        updates = body.model_dump(exclude_unset=True)
        new_name = updates.get("name", attr.name)
        if new_name is None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="User-defined attribute name cannot be null",
            )
        expression = updates.get("expression", attr.expression)
        if expression is None:
            raise HTTPException(status_code=422, detail="expression must be a SQL expression")
        expression_changed = expression != attr.expression
        output_data_type = (
            _normalize_output_type(updates["output_data_type"])
            if "output_data_type" in updates else attr.output_data_type
        )
        if output_data_type != attr.output_data_type:
            measures = (await db.execute(select(Measure).where(
                Measure.model_id == model_id,
                Measure.user_defined_attribute_id == attr.id,
            ))).scalars()
            for measure in measures:
                if reason := measure_attribute_type_error(
                    measure.default_agg, attr.name, output_data_type,
                ):
                    raise HTTPException(
                        status_code=409, detail=f"Cannot change the attribute used by '{measure.name}'. {reason}",
                    )
        definition_changed = expression_changed or output_data_type != attr.output_data_type
        proposed_name = new_name if new_name != attr.name else None
        # F-016-06 / Bug-10624 / Bug-10638: a generated UDA's own expression,
        # or the same expression repointed to another column, passes the same
        # catalogue as a hand-written one (the catalogue covers the generator).
        validation = None
        if definition_changed or body.revalidate or attr.validated:
            _normalize_output_type(output_data_type)
            validation = await _validate_expression_for_table(
                db=db,
                table=table,
                expression=expression,
                attribute_id=attr.id,
                new_name=proposed_name,
            )
        elif proposed_name is not None:
            await _check_name_for_table(
                db=db, table=table, expression=expression,
                attribute_id=attr.id, new_name=proposed_name,
            )

        if not is_date_anchor_type(output_data_type) and is_date_anchor_type(
            attr.output_data_type
        ):
            await assert_uda_not_default_date(
                db, model_id=model_id, attribute_id=attr.id,
            )

        if new_name != attr.name:
            # Bug-10639: other UDAs use this one by name; renaming it would
            # leave them pointing at nothing.
            dependents = await uda_dependents(
                db, table_id=table.id, name=attr.name, exclude_id=attr.id
            )
            if dependents:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        f"Cannot rename '{attr.name}': it is used by "
                        f"{', '.join(dependents)}"
                    ),
                )
        repaired = proved = False
        discovered: dict = {}
        if validation is not None and (
            body.revalidate
            or not attr.validated
            or (definition_changed and validation.depends_on_invalid_attribute)
        ):
            await _require_source_proof(
                db, table=table, validation=validation, project_id=project_id,
                current_user=current_user, output_data_type=output_data_type,
                discovered=discovered,
            )
            repaired = not attr.validated
            proved = True

        try:
            attr.name = new_name
            if validation is not None and validation.canonical_expression is not None:
                expression = validation.canonical_expression
            attr.expression = expression
            attr.output_data_type = output_data_type
            if "description" in updates and updates["description"] != attr.description:
                await _sync_description(db, attr, updates["description"])
                attr.description = updates["description"]
            if repaired:
                attr.validated = True
                attr.validation_error = None
            if validation is not None:
                await _replace_refs(db, attr.id, validation.referenced_column_ids)
            validity_changed = repaired
            if expression_changed or proved:
                # References are persisted on each UDA, so changing an upstream
                # definition must refresh the whole dependent closure in this
                # same locked transaction. Otherwise drift checks keep treating
                # the old physical columns as live inputs.
                await db.flush()
                if await _reverify_dependents(
                    db, table=table, attr=attr, project_id=project_id,
                    current_user=current_user, refuse_broken=not proved,
                    discovered=discovered,
                ):
                    validity_changed = True
            if validity_changed or definition_changed:
                # Bug-10623: a repaired or newly refused attribute makes the
                # fields built on it valid or invalid (and the model's lists say
                # so). A changed definition can also break them, for example a
                # SUM measure over an attribute that is now text. The edit is a
                # draft change: aggregates keep serving the deployed version
                # until a deploy decides whether they still fit.
                from shared.semantic.model_validator import revalidate_model

                await db.flush()
                await revalidate_model(model_id, db, aggregates=False)
            await db.commit()
        except IntegrityError:
            await db.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"User-defined attribute '{new_name}' already exists for this table",
            )
        except Exception:
            await db.rollback()
            raise
        await db.refresh(attr)
        return await _build_response(db, attr)


async def _reverify_dependents(
    db,
    *,
    table: ModelTable,
    attr: UserDefinedAttribute,
    project_id: UUID,
    current_user: CurrentUser,
    refuse_broken: bool,
    discovered: dict,
) -> bool:
    """Refresh the dependent closure of ``attr``; report whether any validity changed.

    Every dependent is proved at the source with the new upstream definition.
    A refused dependent that passes is restored. A valid dependent the new
    definition breaks is marked invalid and its fields follow; with
    ``refuse_broken`` the edit is refused instead, naming each such dependent,
    as it is for a dependent that fails the static check.
    """
    dependent_names = await _transitive_uda_dependents(
        db, table_id=table.id, name=attr.name, exclude_id=attr.id,
    )
    if not dependent_names:
        return False
    dependent_keys = {name.lower() for name in dependent_names}
    dependent_rows = (
        await db.execute(
            select(UserDefinedAttribute).where(UserDefinedAttribute.table_id == table.id)
        )
    ).scalars().all()
    changed = False
    broken: list[str] = []
    for dependent in dependent_rows:
        if dependent.name.lower() not in dependent_keys:
            continue
        _normalize_output_type(dependent.output_data_type)
        dependent_validation = await _validate_expression_for_table(
            db=db, table=table, expression=dependent.expression, attribute_id=dependent.id,
        )
        await _replace_refs(db, dependent.id, dependent_validation.referenced_column_ids)
        proof = await _probe_uda_expression_live(
            db, table=table, validation=dependent_validation, project_id=project_id,
            current_user=current_user, sample=False,
            expected_output_type=dependent.output_data_type, discovered=discovered,
        )
        if proof.success and not dependent.validated:
            dependent.validated = True
            dependent.validation_error = None
            changed = True
        elif not proof.success and dependent.validated:
            if refuse_broken:
                broken.append(f"{dependent.name}: {proof.error}")
                continue
            dependent.validated = False
            dependent.validation_error = proof.error
            changed = True
    if broken:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=(
                f"Cannot change '{attr.name}': the source rejects attributes "
                "that use it. " + "; ".join(broken)
            ),
        )
    return changed


async def _current_source_columns(
    db, *, table: ModelTable, project_id: UUID, current_user: CurrentUser,
) -> dict[str, dict] | str:
    """The registered table's columns from governed source discovery, or why not.

    The connection is fenced until commit so the probe that follows runs on
    the same source the types came from.
    """
    revision = await discovery_connection_revision(db, table, project_id=project_id)
    if revision is None:
        return "Source not found for this table."
    try:
        discovered = await discover_model_table_columns(
            project_id=project_id, model_id=table.model_id, table_id=table.id,
            bearer=forward_user_token(current_user),
        )
    except HTTPException as exc:
        return f"Source column discovery failed: {exc.detail}"
    except httpx.RequestError:
        return "Source column discovery is unavailable. Retry the validation."
    await lock_discovery_connections(db, project_id=project_id, revisions=(revision,))
    if await discovery_connection_revision(db, table, project_id=project_id) != revision:
        return "The source connection changed during validation. Retry the validation."
    return {column["column_name"]: column for column in discovered}


@router.delete(
    "/{attr_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[require_role("modeler")],
)
async def delete_user_defined_attribute(
    project_id: UUID,
    model_id: UUID,
    table_id: UUID,
    attr_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> None:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await acquire_model_definition_lock(db, model_id)
        await _load_table_or_404(db, model_id=model_id, table_id=table_id)
        attr = await load_scoped_record(db, UserDefinedAttribute, attr_id, model_id=model_id, table_id=table_id)
        if attr is None:
            raise HTTPException(status_code=404, detail="User-defined attribute not found")

        # Bug-1505 / F-016-08: shared guard rejects deletion when the UDA is
        # referenced by a dimension, measure, hierarchy-level key, or
        # hierarchy-level attribute. Same check as the table-attributes delete
        # path so neither endpoint can orphan a hierarchy level.
        await assert_uda_deletable(db, model_id=model_id, attribute_id=attr_id)

        await db.delete(attr)
        await db.commit()


async def _probe_uda_expression_live(
    db,
    *,
    table: ModelTable,
    validation: UdaValidationResult,
    project_id: UUID,
    current_user: CurrentUser,
    sample: bool,
    expected_output_type: str,
    discovered: dict,
) -> UserDefinedAttributeLiveValidationResult:
    """Run a bounded authoring probe on the model's registered source.

    ``discovered`` holds this request's source discovery, made once.
    """
    from shared.db.models import DataSource
    from src.api._scope import resolve_source_connection

    source_id = getattr(table, "source_id", None)
    source = await load_scoped_record(db, DataSource, source_id, model_id=table.model_id)
    if source is None:
        return UserDefinedAttributeLiveValidationResult(
            executed=False, success=False,
            error="Source not found for this table.", sample_value=None,
        )
    if "columns" not in discovered:
        discovered["columns"] = await _current_source_columns(
            db, table=table, project_id=project_id, current_user=current_user,
        )
    try:
        connection = await resolve_source_connection(
            db, source, expected_project_id=project_id
        )
    except HTTPException as exc:
        return UserDefinedAttributeLiveValidationResult(
            executed=False, success=False,
            error=str(exc.detail), sample_value=None,
        )
    columns = discovered["columns"]
    if isinstance(columns, str) or not operand_types_match_source(validation, columns):
        return UserDefinedAttributeLiveValidationResult(
            executed=False, success=False, sample_value=None,
            error=columns if isinstance(columns, str) else (
                "The source's current column types do not match the model's saved column "
                "types. Sync the table's columns from the source, then retry."
            ),
        )

    # The probe reads the stored relation, as governed queries and the drift
    # revalidation of the same attribute do.
    return await probe_uda_expression(
        db, physical_name=table.physical_name,
        connection=connection, expression=validation.expanded_expression,
        referenced_column_types=validation.referenced_column_types,
        tenant_slug=current_user.tenant_id, sample=sample,
        expected_output_type=expected_output_type,
    )


async def _require_source_proof(
    db,
    *,
    table: ModelTable,
    validation: UdaValidationResult,
    project_id: UUID,
    current_user: CurrentUser,
    output_data_type: str,
    discovered: dict,
) -> None:
    proof = await _probe_uda_expression_live(
        db, table=table, validation=validation, project_id=project_id,
        current_user=current_user, sample=False, expected_output_type=output_data_type,
        discovered=discovered,
    )
    if not proof.success:
        raise HTTPException(status_code=422, detail=proof.error)


@router.post(
    "/validate",
    response_model=UserDefinedAttributeValidateResponse,
    dependencies=[require_role("modeler")],
)
async def validate_user_defined_attribute_expression(
    project_id: UUID,
    model_id: UUID,
    table_id: UUID,
    body: UserDefinedAttributeValidateRequest,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> UserDefinedAttributeValidateResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        table = await _get_table_or_404(
            db,
            project_id=project_id,
            model_id=model_id,
            table_id=table_id,
        )
        try:
            output_data_type = _normalize_output_type(body.output_data_type)
            validation = await _validate_expression_for_table(
                db=db,
                table=table,
                expression=body.expression,
            )
        except HTTPException as exc:
            # Static validation failed — do NOT claim live success.
            return UserDefinedAttributeValidateResponse(
                parse_valid=False,
                columns_resolved=False,
                referenced_columns=[],
                unsupported_functions=[],
                live_validation=UserDefinedAttributeLiveValidationResult(
                    executed=False,
                    success=False,
                    error=str(exc.detail),
                    sample_value=None,
                ),
            )
        # Static validation passed — now actually execute against the source.
        # F-016-03: never report live success without an execution.
        live = await _probe_uda_expression_live(
            db,
            table=table,
            validation=validation,
            project_id=project_id,
            current_user=current_user,
            sample=True,
            expected_output_type=output_data_type,
            discovered={},
        )
        return UserDefinedAttributeValidateResponse(
            parse_valid=validation.parse_valid,
            columns_resolved=validation.columns_resolved,
            referenced_columns=validation.referenced_columns,
            unsupported_functions=validation.unsupported_functions,
            live_validation=live,
        )
