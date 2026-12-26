"""
ModelTable CRUD routes — tables belonging to a DataSource.
"""
from __future__ import annotations

import re
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select, update as sa_update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload

from shared.auth.project_access import load_scoped_record
from shared.connector_qualify import check_registrable_name
from src.api._source_types import TABLE_CONNECTOR, effective_column_type
from shared.db.models import (
    DataSource,
    DataQualityRule,
    DataTag,
    Dimension,
    DrillThroughSet,
    HierarchyDefinition,
    HierarchyLevel,
    HierarchyLevelAttribute,
    Join,
    Measure,
    ModelColumn,
    ModelTable,
    ProjectConnection,
    RowSecurityRule,
    UserDefinedAttribute,
    UserDefinedAttributeColumnRef,
    data_tag_columns,
)
from shared.db.session import get_tenant_db
from shared.schemas.domains.dimensions_measures import FIELD_NAME_MAX_LENGTH
from shared.schemas.pydantic_models import (
    ModelTableClassification,
    ModelTableCreate,
    ModelTableResponse,
    ModelTableUpdate,
    TableAnalysisResponse,
    TableAttributeResponse,
)
from src.api._model_lock import acquire_model_definition_lock
from src.api._scope import ensure_calendar_table_in_model, ensure_model_in_project
from src.auth.middleware import CurrentUser, forbid_embed_user
from src.auth.rbac import require_role
from shared.schema_drift.remediation import copy_registered_column
from shared.semantic.model_validator import measure_source_table_error
from shared.semantic.graph_order import is_fact_table
from shared.semantic.model_table_alias import (
    ModelTableAliasError,
    validate_alias_columns,
    validate_alias_identity,
)

# Aliases are emitted into SQL as ``"<alias>"`` and into the catalog as a
# bare identifier; the regex keeps them safe in both places.
_ALIAS_RE = re.compile(r"^[a-z][a-z0-9_]*$")


def _validate_alias_format(alias: str) -> None:
    if not _ALIAS_RE.match(alias):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"Alias {alias!r} is invalid. Must start with a lowercase "
                f"letter and contain only lowercase letters, digits, and "
                f"underscores."
            ),
        )


async def _assert_alias_unique_in_model(
    db, model_id: UUID, alias: str, *, exclude_table_id: UUID | None = None
) -> None:
    stmt = select(func.count()).where(
        ModelTable.model_id == model_id,
        ModelTable.alias == alias,
    )
    if exclude_table_id is not None:
        stmt = stmt.where(ModelTable.id != exclude_table_id)
    result = await db.execute(stmt)
    if (result.scalar() or 0) > 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Alias {alias!r} is already in use within this model.",
        )

async def _derive_auto_alias(db, model_id: UUID, physical_name: str) -> str:
    """Derive the next auto-generated alias for *physical_name* in this model.

    Returns ``base_name`` when no alias with that prefix exists in the model,
    otherwise ``base_name_2``, ``base_name_3``, etc.  Mirrors the
    ``_next_alias`` pattern in ``calendar.py`` -- queries actual aliases in
    the model (not physical_name counts) so cross-physical-name collisions
    are handled correctly during retry.
    """
    base_name = physical_name.split(".")[-1]  # strip schema prefix
    existing = (
        await db.execute(
            select(ModelTable.alias).where(ModelTable.model_id == model_id)
        )
    ).scalars().all()
    used = set(existing)
    if base_name not in used:
        return base_name
    n = 2
    while f"{base_name}_{n}" in used:
        n += 1
    return f"{base_name}_{n}"


async def _get_scoped_canonical_table(
    db, project_id: UUID, model_id: UUID, source_id: UUID, table_id: UUID
) -> ModelTable:
    """Resolve an explicit alias target without leaking foreign rows."""
    await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
    result = await db.execute(
        select(ModelTable).where(
            ModelTable.id == table_id,
            ModelTable.model_id == model_id,
            ModelTable.source_id == source_id,
        )
    )
    canonical = result.scalar_one_or_none()
    if canonical is None:
        raise HTTPException(status_code=404, detail="ModelTable not found")
    if canonical.alias_of_table_id is not None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="An alias must reference a canonical ModelTable directly.",
        )
    return canonical


async def _assert_no_alias_dependents(db, table: ModelTable) -> None:
    """Keep a canonical row from being deleted or reclassified under aliases.

    This existence check intentionally is not model-scoped: the self-FK is
    tenant-schema-wide, so an out-of-band cross-model alias still prevents a
    canonical delete/reclassification.  Only the boolean outcome is exposed;
    no foreign row identity or ownership detail is returned to the caller.
    """
    result = await db.execute(
        select(ModelTable.id)
        .where(
            or_(
                ModelTable.alias_of_table_id == table.id,
                ModelTable.id.in_(select(ModelColumn.model_table_id).where(
                    ModelColumn.alias_of_column_id.in_(select(ModelColumn.id).where(
                        ModelColumn.model_table_id == table.id,
                    )),
                )),
            ),
        )
        .limit(1)
    )
    if result.scalar_one_or_none() is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "Cannot delete or reclassify this canonical table while an "
                "alias or calendar companion depends on it. Remove the dependent occurrences first."
            ),
        )


async def _assert_alias_has_no_semantic_rows(
    db, table_id: UUID, *, model_id: UUID
) -> None:
    """Reject alias conversion when the occurrence already owns semantics.

    An explicit alias is an occurrence for joins and group membership. Measures,
    dimensions, UDAs and hierarchy definitions stay attached to the canonical
    occurrence; converting an already-authored table would otherwise leave
    copied semantic rows behind and make later canonical remapping ambiguous.
    """
    column_ids = (
        await db.execute(
            select(ModelColumn.id).where(ModelColumn.model_table_id == table_id)
        )
    ).scalars().all()
    uda_ids = (
        await db.execute(
            select(UserDefinedAttribute.id).where(
                UserDefinedAttribute.table_id == table_id
            )
        )
    ).scalars().all()

    blockers: list[str] = []
    if uda_ids:
        blockers.append("user-defined attributes")

    if column_ids or uda_ids:
        dimension_filters = []
        measure_filters = []
        hierarchy_key_filters = []
        hierarchy_attribute_filters = []
        if column_ids:
            dimension_filters.append(Dimension.source_column_id.in_(column_ids))
            measure_filters.extend(
                (
                    Measure.source_column_id.in_(column_ids),
                    Measure.semi_additive_account_column_id.in_(column_ids),
                    Measure.resolved_date_col_id.in_(column_ids),
                    Measure.date_dimension_column_id.in_(column_ids),
                )
            )
            hierarchy_key_filters.append(HierarchyLevel.key_attribute_id.in_(column_ids))
            hierarchy_attribute_filters.append(
                HierarchyLevelAttribute.attribute_id.in_(column_ids)
            )
        if uda_ids:
            dimension_filters.append(Dimension.user_defined_attribute_id.in_(uda_ids))
            measure_filters.extend(
                (
                    Measure.user_defined_attribute_id.in_(uda_ids),
                    Measure.date_dimension_uda_id.in_(uda_ids),
                )
            )
            hierarchy_key_filters.append(HierarchyLevel.key_attribute_id.in_(uda_ids))
            hierarchy_attribute_filters.append(
                HierarchyLevelAttribute.attribute_id.in_(uda_ids)
            )
        if dimension_filters:
            dimension_id = (
                await db.execute(
                    select(Dimension.id)
                    .where(
                        Dimension.model_id == model_id,
                        or_(*dimension_filters),
                    )
                    .limit(1)
                )
            ).scalar_one_or_none()
            if dimension_id is not None:
                blockers.append("dimensions")
        if measure_filters:
            measure_id = (
                await db.execute(
                    select(Measure.id)
                    .where(
                        Measure.model_id == model_id,
                        or_(*measure_filters),
                    )
                    .limit(1)
                )
            ).scalar_one_or_none()
            if measure_id is not None:
                blockers.append("measures")
        if hierarchy_key_filters:
            level_id = (
                await db.execute(
                    select(HierarchyLevel.id)
                    .join(
                        HierarchyDefinition,
                        HierarchyDefinition.id == HierarchyLevel.hierarchy_id,
                    )
                    .where(
                        HierarchyDefinition.model_id == model_id,
                        or_(*hierarchy_key_filters),
                    )
                    .limit(1)
                )
            ).scalar_one_or_none()
        else:
            level_id = None
        if hierarchy_attribute_filters:
            attribute_id = (
                await db.execute(
                    select(HierarchyLevelAttribute.id)
                    .join(
                        HierarchyLevel,
                        HierarchyLevel.id == HierarchyLevelAttribute.level_id,
                    )
                    .join(
                        HierarchyDefinition,
                        HierarchyDefinition.id == HierarchyLevel.hierarchy_id,
                    )
                    .where(
                        HierarchyDefinition.model_id == model_id,
                        or_(*hierarchy_attribute_filters),
                    )
                    .limit(1)
                )
            ).scalar_one_or_none()
        else:
            attribute_id = None
        if level_id is not None or attribute_id is not None:
            blockers.append("hierarchy levels")

        uda_ref_id = (
            await db.execute(
                select(UserDefinedAttributeColumnRef.id)
                .join(
                    UserDefinedAttribute,
                    UserDefinedAttribute.id == UserDefinedAttributeColumnRef.attribute_id,
                )
                .where(
                    UserDefinedAttribute.model_id == model_id,
                    UserDefinedAttributeColumnRef.column_id.in_(column_ids),
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if uda_ref_id is not None:
            blockers.append("user-defined attribute references")

        tag_column_id = (
            await db.execute(
                select(data_tag_columns.c.model_column_id)
                .join(
                    DataTag,
                    DataTag.id == data_tag_columns.c.tag_id,
                )
                .where(
                    DataTag.model_id == model_id,
                    data_tag_columns.c.model_column_id.in_(column_ids),
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if tag_column_id is not None:
            blockers.append("data classification tags")

        quality_rule_id = (
            await db.execute(
                select(DataQualityRule.id)
                .where(
                    DataQualityRule.model_id == model_id,
                    DataQualityRule.target_type == "column",
                    DataQualityRule.target_id.in_(column_ids),
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if quality_rule_id is not None:
            blockers.append("data quality rules")

    calendar_binding_id = (
        await db.execute(
            select(Measure.id)
            .where(
                Measure.model_id == model_id,
                Measure.calendar_model_table_id == table_id,
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if calendar_binding_id is not None:
        blockers.append("measure calendar bindings")

    security_mapping_id = (
        await db.execute(
            select(RowSecurityRule.id)
            .where(
                RowSecurityRule.model_id == model_id,
                RowSecurityRule.mapping_table_id == table_id,
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if security_mapping_id is not None:
        blockers.append("row-security mappings")

    drill_through_id = (
        await db.execute(
            select(DrillThroughSet.id)
            .join(Measure, Measure.id == DrillThroughSet.measure_id)
            .where(
                Measure.model_id == model_id,
                DrillThroughSet.source_table_id == table_id,
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if drill_through_id is not None:
        blockers.append("drill-through definitions")

    if blockers:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "Cannot turn a table with existing "
                + ", ".join(blockers)
                + " into an alias; define those semantics on the canonical "
                "table first."
            ),
        )


router = APIRouter(
    prefix="/projects/{project_id}/models/{model_id}/sources/{source_id}/tables",
    tags=["tables"],
)

# ModelBuilder opens every table node at once.  Keep that consumer off the
# source-scoped CRUD route so it can hydrate all table attributes in one
# model-scoped request instead of issuing one attributes request per node
# (Bug-9158).
batch_router = APIRouter(
    prefix="/projects/{project_id}/models/{model_id}/tables",
    tags=["tables"],
)


class ModelTableWithAttributesResponse(BaseModel):
    table: ModelTableResponse
    attributes: list[TableAttributeResponse]


def _table_attribute_responses(table: ModelTable) -> list[TableAttributeResponse]:
    """Serialize physical columns and UDAs for the batch canvas response."""
    physical = [
        TableAttributeResponse(
            kind="physical",
            id=column.id,
            alias_of_column_id=getattr(column, "alias_of_column_id", None),
            table_id=table.id,
            name=column.column_name,
            display_name=column.display_name,
            description=column.description,
            is_hidden=column.is_hidden,
            hidden_reason=column.hidden_reason,
            is_primary_key=column.is_primary_key,
            data_type=effective_column_type(table, column),
            is_user_defined=False,
            validated=None,
            validation_error=None,
        )
        for column in table.columns
    ]
    user_defined = [
        TableAttributeResponse(
            kind="user_defined",
            id=attribute.id,
            table_id=table.id,
            name=attribute.name,
            display_name=None,
            description=attribute.description,
            is_hidden=False,
            is_primary_key=False,
            data_type=attribute.output_data_type,
            is_user_defined=True,
            is_generated=attribute.is_generated,
            expression=attribute.expression,
            validated=attribute.validated,
            validation_error=attribute.validation_error,
        )
        for attribute in table.user_defined_attributes
    ]
    return sorted(physical + user_defined, key=lambda attribute: attribute.name.lower())


async def _get_scoped_source(
    db, project_id: UUID, model_id: UUID, source_id: UUID
) -> DataSource:
    """Prove the project -> model -> source chain before any read or write.

    Bug-8862: see :func:`_get_scoped_table` for why the project link is not
    optional.
    """
    await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
    source = await load_scoped_record(db, DataSource, source_id, model_id=model_id)
    if source is None:
        raise HTTPException(status_code=404, detail="DataSource not found")
    return source


async def _get_scoped_table(
    db,
    project_id: UUID,
    model_id: UUID,
    source_id: UUID,
    table_id: UUID,
    *,
    with_columns: bool = False,
) -> ModelTable:
    """Prove the full project -> model -> source -> table chain.

    Bug-8862: these handlers took ``project_id`` as a path parameter and never
    used it, chaining only source -> model. RBAC (``require_role``) reads
    ``project_id`` from the path and checks the CALLER'S binding for that
    project; it never proves the nested resource belongs to it. So a same-tenant
    caller authorised for one project could read or mutate another project's
    tables purely by substituting ids.

    404 rather than 403 on a mismatch: confirming the resource exists elsewhere
    in the tenant would itself leak cross-project information.

    The project -> model hop goes through the shared
    ``_scope.ensure_model_in_project`` rather than a private clone: Bug-8870
    records that ``refresh.py``/``pockets.py``/``row_security.py`` each carry a
    byte-equivalent ``_get_scoped_model``, and that two competing names for one
    primitive is what makes a repo-wide "does every nested handler bind its
    chain" coverage guard structurally blind to half its targets.

    ``with_columns`` eager-loads ``ModelTable.columns`` for the analyzer paths,
    which read them outside the lazy-load-safe async context.
    """
    await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
    statement = select(ModelTable).where(
        ModelTable.id == table_id,
        ModelTable.model_id == model_id,
        ModelTable.source_id == source_id,
    )
    if with_columns:
        statement = statement.options(selectinload(ModelTable.columns))
    table = (await db.execute(statement)).scalar_one_or_none()
    if table is None:
        raise HTTPException(status_code=404, detail="ModelTable not found")
    return table


async def _assert_measures_allow_table_type(db, table: ModelTable, requested_type: str) -> None:
    if not is_fact_table(table) or is_fact_table({"table_type": requested_type}):
        return
    measure = (await db.execute(select(Measure.name).where(
        Measure.model_id == table.model_id,
        or_(
            Measure.source_column_id.in_(select(ModelColumn.id).where(
                ModelColumn.model_table_id == table.id,
            )),
            Measure.user_defined_attribute_id.in_(select(UserDefinedAttribute.id).where(
                UserDefinedAttribute.table_id == table.id,
            )),
        ),
    ).order_by(Measure.name).limit(1))).scalar_one_or_none()
    if measure is not None:
        raise HTTPException(
            status_code=409,
            detail=f"Remove or repoint measure '{measure}' before changing this fact table's type.",
        )


async def _finish_table_type_change(db, t: ModelTable, old_type: str) -> None:
    """Shared side effects of a table-type transition (Bug-10222, Bug-14522).

    Shared by update_table and apply_classification so both public writers
    leave the same state: a table becoming a fact must belong to at most one
    fact group; a table becoming ``calendar`` is registered as a calendar; a
    table leaving ``calendar`` is unbound. Callers hold the model-definition
    lock, flush the new type first and revalidate the model after the whole
    mutation.
    """
    if is_fact_table(t):
        from src.api.fact_groups import validate_single_fact_group_membership

        await validate_single_fact_group_membership(db, t.model_id)
    if t.table_type == "calendar":
        from src.api.calendar import auto_register_calendar_from_classification
        await auto_register_calendar_from_classification(db, t)
    elif old_type == "calendar":
        t.calendar_table_id = None
        await db.flush()


def _is_alias_violation(exc: IntegrityError) -> bool:
    """True when an IntegrityError is the unique (model_id, alias) constraint
    (Bug-3577, migration 0150) tripping on a concurrent alias collision that
    raced past the app-level ``_assert_alias_unique_in_model`` check."""
    return "uq_model_tables_model_id_alias" in str(getattr(exc, "orig", exc))


_MAX_ALIAS_RETRIES = 3


async def create_model_table(
    db,
    *,
    project_id: UUID,
    model_id: UUID,
    source_id: UUID,
    body: ModelTableCreate,
) -> ModelTable:
    """Add one ModelTable (and an alias's column copies) without committing.

    The caller has proven project -> model and holds the model definition
    lock. Shared by ``create_table`` and the fact-group assistant's one
    transaction apply (Bug-10504), so both run the same checks.
    """
    source = await _get_scoped_source(db, project_id, model_id, source_id)

    canonical: ModelTable | None = None
    effective_physical_name = body.physical_name
    if body.alias_of_table_id is None:
        connector = None
        if effective_physical_name.count(".") == 2:  # the only length whose meaning depends on the source
            connector = await db.scalar(select(ProjectConnection.connection_type).where(
                ProjectConnection.id == source.project_connection_id,
            ))
        try:
            check_registrable_name(effective_physical_name, connector=connector)
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
    if body.alias_of_table_id is not None:
        canonical = await _get_scoped_canonical_table(
            db,
            project_id,
            model_id,
            source_id,
            body.alias_of_table_id,
        )
        if body.table_type != canonical.table_type:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="An alias must use the canonical table type.",
            )
        if body.physical_name != canonical.physical_name:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=(
                    "An alias must use the canonical physical table; "
                    "the supplied physical_name does not match."
                ),
            )
        calendar = await ensure_calendar_table_in_model(
            db, project_id=project_id, model_id=model_id,
            calendar_table_id=getattr(canonical, "calendar_table_id", None),
            required=canonical.table_type == "calendar",
        )
        if calendar is not None and calendar.data_source_id != source_id:
            raise HTTPException(status_code=422, detail="The canonical calendar must belong to this source.")
        effective_physical_name = canonical.physical_name

    # Auto-generate alias if not provided.
    # Count existing aliases in this model and append a sequence number.
    user_supplied_alias = body.alias
    alias = user_supplied_alias
    if alias:
        _validate_alias_format(alias)
        await _assert_alias_unique_in_model(db, model_id, alias)
    else:
        alias = await _derive_auto_alias(db, model_id, effective_physical_name)

    # Bug-5426: wrap the alias INSERT + flush in a SAVEPOINT-protected
    # retry loop so a concurrent duplicate alias (racing past the
    # app-level ``_assert_alias_unique_in_model`` check) triggers a
    # graceful re-derive instead of an HTTP 500.  Mirrors the pattern
    # established in ``calendar.py::_create_calendar_alias``.
    for _attempt in range(_MAX_ALIAS_RETRIES):
        table = ModelTable(
            model_id=model_id,
            source_id=source_id,
            alias_of_table_id=(canonical.id if canonical is not None else None),
            calendar_table_id=(getattr(canonical, "calendar_table_id", None) if canonical is not None else None),
            table_type=body.table_type,
            physical_name=effective_physical_name,
            alias=alias,
            display_name=body.display_name,
        )
        try:
            async with db.begin_nested():
                db.add(table)
                await db.flush()  # assign table.id before cloning sibling columns
            if canonical is not None:
                try:
                    validate_alias_identity(table, canonical)
                except ModelTableAliasError as exc:
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                        detail=str(exc),
                    ) from exc
            break
        except IntegrityError as exc:
            if not _is_alias_violation(exc):
                raise
            if user_supplied_alias:
                # User-supplied alias collision -- do not retry with a
                # different one; report the conflict.
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Alias {alias!r} is already in use within this model.",
                ) from exc
            # Auto-generated alias collision -- re-derive and retry.
            alias = await _derive_auto_alias(db, model_id, effective_physical_name)
    else:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Could not allocate a unique table alias after retries.",
        )

    if canonical is not None:
        # Alias occurrences may carry their own ModelColumn rows for
        # existing Join authoring, but never receive semantic rows.
        canonical_columns = (
            await db.execute(
                select(ModelColumn).where(
                    ModelColumn.model_table_id == canonical.id
                )
            )
        ).scalars().all()
        alias_columns: list[ModelColumn] = []
        for col in canonical_columns:
            alias_column = copy_registered_column(col, table.id, source_column_id=col.id)
            alias_columns.append(alias_column)
            db.add(alias_column)
        try:
            validate_alias_columns(canonical_columns, alias_columns)
        except ModelTableAliasError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=str(exc),
            ) from exc

    return table


@router.post(
    "",
    response_model=ModelTableResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[require_role("modeler")],
)
async def create_table(
    project_id: UUID,
    model_id: UUID,
    source_id: UUID,
    body: ModelTableCreate,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> ModelTableResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        # Bug-8862: prove project -> model BEFORE taking the model lock, so an
        # unauthorised caller cannot contend on another project's advisory lock.
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await acquire_model_definition_lock(db, model_id)  # Bug-7982 cross-family lock (read-modify-write: entity read UNDER lock)
        table = await create_model_table(
            db, project_id=project_id, model_id=model_id, source_id=source_id, body=body,
        )
        try:
            await db.commit()
        except IntegrityError as exc:
            await db.rollback()
            raise
        await db.refresh(table)
        return ModelTableResponse.model_validate(table)


@router.get("", response_model=list[ModelTableResponse], dependencies=[require_role("modeler")])
async def list_tables(
    project_id: UUID,
    model_id: UUID,
    source_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> list[ModelTableResponse]:
    async for db in get_tenant_db(current_user.tenant_id):
        # Bug-8862: the WHERE clause below already conjoins ``model_id``, so
        # proving project -> model is what closes the cross-project read.
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        result = await db.execute(
            select(ModelTable).where(
                ModelTable.source_id == source_id,
                ModelTable.model_id == model_id,
            )
        )
        return [ModelTableResponse.model_validate(t) for t in result.scalars().all()]


@batch_router.get(
    "/with-attributes",
    response_model=list[ModelTableWithAttributesResponse],
    dependencies=[require_role("modeler")],
)
async def list_tables_with_attributes(
    project_id: UUID,
    model_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> list[ModelTableWithAttributesResponse]:
    """Return every visible model table and its attributes in one request.

    The Builder canvas renders an attribute list for every table.  The old
    client fetched the table catalogue per source and then fetched attributes
    per table, producing a request fan-out proportional to model size.  This
    endpoint includes modeller-registered calendars and aliases, as
    ``list_tables`` does, while using select-in loading for the two attribute
    collections, so the client has one stable batch contract (Bug-9158).
    """
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        result = await db.execute(
            select(ModelTable)
            .options(
                TABLE_CONNECTOR,
                selectinload(ModelTable.columns),
                selectinload(ModelTable.user_defined_attributes),
            )
            .where(
                ModelTable.model_id == model_id,
            )
            .order_by(ModelTable.alias, ModelTable.id)
        )
        return [
            ModelTableWithAttributesResponse(
                table=ModelTableResponse.model_validate(table),
                attributes=_table_attribute_responses(table),
            )
            for table in result.scalars().unique().all()
        ]


@router.get("/{table_id}", response_model=ModelTableResponse, dependencies=[require_role("modeler")])
async def get_table(
    project_id: UUID,
    model_id: UUID,
    source_id: UUID,
    table_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> ModelTableResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        t = await _get_scoped_table(db, project_id, model_id, source_id, table_id)
        return ModelTableResponse.model_validate(t)


@router.patch(
    "/{table_id}",
    response_model=ModelTableResponse,
    dependencies=[require_role("modeler")],
)
async def update_table(
    project_id: UUID,
    model_id: UUID,
    source_id: UUID,
    table_id: UUID,
    body: ModelTableUpdate,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> ModelTableResponse:
    from shared.semantic.model_validator import revalidate_model

    async for db in get_tenant_db(current_user.tenant_id):
        # Bug-8862: prove project -> model BEFORE taking the model lock.
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await acquire_model_definition_lock(db, model_id)  # Bug-7982 cross-family lock (read-modify-write: entity read UNDER lock)
        t = await _get_scoped_table(db, project_id, model_id, source_id, table_id)
        updates = body.model_dump(exclude_unset=True)

        # Bug-8878: ``calendar_table_id`` is a body foreign key applied by the
        # blanket ``setattr`` loop below. Bug-8862 closed the PATH chain
        # (project -> model -> source -> table); this is the same defect class
        # entering through the PAYLOAD, which the path chain cannot reach.
        # ``calendar_tables.id`` is tenant-schema-wide, so a project-B calendar
        # id satisfies the FK constraint, and the reference is dereferenced
        # without an ownership re-check in at least four places: hierarchies.py
        # (:2966, :3070), hierarchy_health.py (:197-203), measures.py (:434) —
        # and, in a DIFFERENT SERVICE, query-router
        # rewrite/calendar_support.py:_resolve_calendar_binding, whose result
        # reaches rewrite/source_sql.py:3217 as
        # ``LEFT JOIN <calendar.table_name> AS cal``. An unvalidated value here
        # therefore does not merely mis-associate a row; it puts another
        # project's physical table name and column meanings into emitted SQL.
        #
        # The check must run BEFORE the setattr loop: the helper's SELECT
        # autoflushes, so guarding afterwards would send the unvalidated value
        # to the database before it could be refused.
        #
        # An explicit ``null`` is legal and means "unbind" — the helper returns
        # None for it — so the guard keys on the field being PRESENT, not on it
        # being truthy.
        if "calendar_table_id" in updates:
            await ensure_calendar_table_in_model(
                db,
                calendar_table_id=updates["calendar_table_id"],
                model_id=model_id,
                project_id=project_id,
            )

        type_changed = (
            "table_type" in updates and updates["table_type"] != t.table_type
        )
        calendar_changed = "calendar_table_id" in updates and updates["calendar_table_id"] != t.calendar_table_id
        if calendar_changed and t.table_type == "calendar" and t.alias_of_table_id is None:
            await _assert_no_alias_dependents(db, t)
        if (calendar_changed or type_changed) and t.table_type == "dim_detail" and t.alias_of_table_id is None:
            if await db.scalar(select(ModelColumn.id).where(
                ModelColumn.model_table_id == t.id, ModelColumn.alias_of_column_id.is_not(None),
            ).limit(1)):
                raise HTTPException(status_code=409, detail=(
                    "Remove the linked calendar occurrence before changing its calendar or table type."
                ))
        alias_update = "alias_of_table_id" in updates
        canonical: ModelTable | None = None
        if alias_update and updates["alias_of_table_id"] is not None:
            # A canonical row with live aliases cannot become an alias: its
            # children would then point through an alias chain.  Check this
            # before any identity mutation and keep the dependency refusal
            # generic so no foreign occurrence is disclosed.
            await _assert_no_alias_dependents(db, t)
            await _assert_alias_has_no_semantic_rows(
                db, t.id, model_id=model_id
            )
            canonical = await _get_scoped_canonical_table(
                db,
                project_id,
                model_id,
                source_id,
                updates["alias_of_table_id"],
            )
            if canonical.id == t.id:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail="A ModelTable cannot alias itself.",
                )
            requested_type = updates.get("table_type", t.table_type)
            if requested_type != canonical.table_type:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail="An alias must use the canonical table type.",
                )
            current_columns = (
                await db.execute(
                    select(ModelColumn).where(ModelColumn.model_table_id == t.id)
                )
            ).scalars().all()
            canonical_columns = (
                await db.execute(
                    select(ModelColumn).where(
                        ModelColumn.model_table_id == canonical.id
                    )
                )
            ).scalars().all()
            if t.alias_of_table_id != canonical.id:
                # The request names the new parent by id. Resolve each physical
                # attribute only inside that fully qualified parent, then keep
                # the source id as the identity for every subsequent reader.
                source_ids = {
                    (str(canonical.id), column.column_name): column.id
                    for column in canonical_columns
                }
                for column in current_columns:
                    column.alias_of_column_id = source_ids.get(
                        (str(canonical.id), column.column_name)
                    )
            try:
                validate_alias_columns(canonical_columns, current_columns)
            except ModelTableAliasError as exc:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail=str(exc),
                ) from exc
            # The canonical row owns the physical identity.  The update body
            # has no independent physical_name field; if the occurrence was
            # previously registered against the same physical table under a
            # different spelling, derive the canonical value before persisting
            # the explicit relationship.
            updates["physical_name"] = canonical.physical_name
        elif type_changed and t.alias_of_table_id is None:
            await _assert_no_alias_dependents(db, t)
        elif type_changed and t.alias_of_table_id is not None:
            # The target remains authoritative for an alias occurrence.
            canonical = await _get_scoped_canonical_table(
                db,
                project_id,
                model_id,
                source_id,
                t.alias_of_table_id,
            )
            if updates["table_type"] != canonical.table_type:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail="An alias must use the canonical table type.",
                )
        if alias_update and updates["alias_of_table_id"] is None and t.alias_of_table_id is None:
            # No relationship change; this is an ordinary canonical row.
            pass
        elif alias_update and updates["alias_of_table_id"] is None:
            await _assert_no_alias_dependents(db, t)
            await db.execute(
                sa_update(ModelColumn).where(ModelColumn.model_table_id == t.id)
                .values(alias_of_column_id=None)
            )
        if "alias" in updates and updates["alias"] != t.alias:
            new_alias = updates["alias"]
            _validate_alias_format(new_alias)
            await _assert_alias_unique_in_model(
                db, model_id, new_alias, exclude_table_id=t.id
            )
        if type_changed:
            await _assert_measures_allow_table_type(db, t, updates["table_type"])
        old_type = t.table_type
        for k, v in updates.items():
            setattr(t, k, v)
        await db.flush()

        if type_changed:
            await _finish_table_type_change(db, t, old_type)
            await revalidate_model(model_id, db, aggregates=False)

        try:
            await db.commit()
        except IntegrityError as exc:
            await db.rollback()
            raise
        await db.refresh(t)
        return ModelTableResponse.model_validate(t)


@router.delete(
    "/{table_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[require_role("modeler")],
)
async def delete_table(
    project_id: UUID,
    model_id: UUID,
    source_id: UUID,
    table_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> None:
    from shared.semantic.model_validator import revalidate_model
    from src.api._table_cleanup import (
        cleanup_table_dependents,
        is_rls_mapping_integrity_error,
    )
    from src.dependencies.guard import assert_no_declaration_table_references

    async for db in get_tenant_db(current_user.tenant_id):
        # Bug-8862: prove project -> model BEFORE taking the model lock.
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await acquire_model_definition_lock(db, model_id)  # Bug-7982 cross-family lock (read-modify-write: entity read UNDER lock)
        t = await _get_scoped_table(db, project_id, model_id, source_id, table_id)
        if t.alias_of_table_id is None:
            await _assert_no_alias_dependents(db, t)
        await assert_no_declaration_table_references(
            db,
            model_id=model_id,
            table_ids=[table_id],
            operation="delete this table",
        )

        # Bug-6225 [SECURITY]: the FK cascade below removes measures/dimensions/
        # hierarchy levels without touching persona allow-lists or
        # soft-referencing rows that point at them. Run the
        # shared strip + purge + hierarchy orphan-sweep BEFORE the rows vanish
        # (same helper the whole-source delete uses — Bug-7794). The helper also
        # locks this table row and refuses to remove security dependencies.
        await cleanup_table_dependents(db, actor_email=current_user.email, model_id=model_id, table_id=table_id)

        await db.delete(t)
        try:
            await db.flush()
            await revalidate_model(model_id, db, aggregates=False)
            await db.commit()
        except IntegrityError as exc:
            # Safety net: a residual race (an RLS mapping-rule insert past the
            # guard + row lock) surfaces as a clean 409, not a raw 500.
            await db.rollback()
            if is_rls_mapping_integrity_error(exc):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        "Cannot delete this table; it is the mapping table for "
                        "a row-security rule. Retire or re-point those rules "
                        "first."
                    ),
                ) from exc
            raise


async def declared_join_key_column_ids(db, model_id: UUID) -> set[str]:
    """Ids (str) of every column used as a key by a declared join of the model.

    Bug-10645: the table analyzer treats these (and declared primary keys) as
    keys instead of reading ``_id``/``_key`` name suffixes.
    """
    rows = (await db.execute(
        select(Join.left_column_id, Join.right_column_id).where(Join.model_id == model_id)
    )).all()
    return {str(c) for row in rows for c in row if c is not None}


@router.post(
    "/{table_id}/analyze",
    response_model=TableAnalysisResponse,
    dependencies=[require_role("modeler")],
)
async def analyze_table_endpoint(
    project_id: UUID,
    model_id: UUID,
    source_id: UUID,
    table_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> TableAnalysisResponse:
    """Run heuristic auto-analysis on the table and return suggestions."""
    from shared.semantic.table_analyzer import analyze_table

    async for db in get_tenant_db(current_user.tenant_id):
        t = await _get_scoped_table(
            db, project_id, model_id, source_id, table_id, with_columns=True
        )
        analysis = analyze_table(t, await declared_join_key_column_ids(db, model_id))
        return TableAnalysisResponse(
            table_id=analysis.table_id,
            suggested_table_type=analysis.suggested_table_type,
            confidence=analysis.confidence,
            reasoning=analysis.reasoning,
            column_suggestions=[
                {
                    "column_id": s.column_id,
                    "column_name": s.column_name,
                    "suggested_role": s.suggested_role,
                    "reason": s.reason,
                }
                for s in analysis.column_suggestions
            ],
            date_columns=analysis.date_columns,
            potential_calendar_column=analysis.potential_calendar_column,
        )


class RenamePreviewItem(BaseModel):
    type: str           # "dimension" | "measure"
    id: str
    source_column_name: str
    current_name: str
    suggested_name: str


@router.get(
    "/{table_id}/rename-preview",
    response_model=list[RenamePreviewItem],
    dependencies=[require_role("modeler")],
)
async def rename_preview(
    project_id: UUID,
    model_id: UUID,
    source_id: UUID,
    table_id: UUID,
    new_alias: str,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> list[RenamePreviewItem]:
    """Return attributes whose names would change under *new_alias*.

    Only attributes linked to this table via source_column_id are considered.
    Attributes whose suggested name equals their current name are excluded —
    an empty list means no action is needed.
    """
    from src.api._name_resolver import resolve_unique_name

    _validate_alias_format(new_alias)

    async for db in get_tenant_db(current_user.tenant_id):
        t = await _get_scoped_table(db, project_id, model_id, source_id, table_id)

        # Column IDs belonging to this table.
        col_id_rows = (
            await db.execute(
                select(ModelColumn.id, ModelColumn.column_name).where(
                    ModelColumn.model_table_id == table_id
                )
            )
        ).all()
        this_col_ids = {row.id for row in col_id_rows}
        col_name_by_id = {row.id: row.column_name for row in col_id_rows}

        # All dimensions in the model.
        all_dims = (
            await db.execute(
                select(Dimension).where(Dimension.model_id == model_id)
            )
        ).scalars().all()

        # All measures in the model.
        all_meas = (
            await db.execute(
                select(Measure).where(Measure.model_id == model_id)
            )
        ).scalars().all()

        # Build taken set from attrs NOT belonging to this table.
        taken: set[str] = set()
        for d in all_dims:
            if d.source_column_id not in this_col_ids:
                taken.add(d.name.lower())
        for m in all_meas:
            if m.source_column_id not in this_col_ids:
                taken.add(m.name.lower())

        # Strip schema prefix for physical_name comparison (e.g. "public.orders" → "orders").
        physical_base = t.physical_name.split(".")[-1]

        results: list[RenamePreviewItem] = []

        for d in all_dims:
            if d.source_column_id not in this_col_ids:
                continue
            col_name = col_name_by_id.get(d.source_column_id, "")
            suggested = resolve_unique_name(col_name, new_alias, physical_base, taken)
            taken.add(suggested.lower())
            if suggested != d.name:
                results.append(RenamePreviewItem(
                    type="dimension",
                    id=str(d.id),
                    source_column_name=col_name,
                    current_name=d.name,
                    suggested_name=suggested,
                ))

        for m in all_meas:
            if m.source_column_id not in this_col_ids:
                continue
            col_name = col_name_by_id.get(m.source_column_id, "")
            suggested = resolve_unique_name(col_name, new_alias, physical_base, taken)
            taken.add(suggested.lower())
            if suggested != m.name:
                results.append(RenamePreviewItem(
                    type="measure",
                    id=str(m.id),
                    source_column_name=col_name,
                    current_name=m.name,
                    suggested_name=suggested,
                ))

        return results


class ClassificationOverride(BaseModel):
    column_id: str
    role: str  # "measure" | "dimension" | "ignore"


class ClassificationChange(BaseModel):
    attribute_id: UUID
    attribute_source: Literal["physical_column", "user_defined_attribute"]
    role: Literal["measure", "dimension", "date_key", "ignore", "none"]
    name: str | None = Field(default=None, max_length=FIELD_NAME_MAX_LENGTH)
    display_name: str | None = None


class ApplyClassificationRequest(BaseModel):
    # Bug-8626: this endpoint is a second public ModelTable.table_type writer,
    # so it must share the create/update domain rather than accept a free string
    # such as "Fact" that bypasses the case-sensitive one-fact index.
    table_type: ModelTableClassification | None = None
    overrides: list[ClassificationOverride] = []
    # Explicit editor changes share this request's existing transaction.
    changes: list[ClassificationChange] | None = None


class ApplyClassificationResponse(BaseModel):
    dimensions_created: int
    measures_created: int
    table_type_applied: str | None


@router.post(
    "/{table_id}/apply-classification",
    response_model=ApplyClassificationResponse,
    dependencies=[require_role("modeler")],
)
async def apply_classification(
    project_id: UUID,
    model_id: UUID,
    source_id: UUID,
    table_id: UUID,
    body: ApplyClassificationRequest,
    request: Request,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> ApplyClassificationResponse:
    """Apply auto-classification results with user overrides.

    Runs the heuristic analyzer and merges user overrides. Each column with
    no field built on it yet becomes a dimension or a measure through the
    ordinary field owners, named after its column with the table's alias or
    physical name as a prefix when that name is already taken in the model.
    A column that already has a field keeps it.
    """
    from shared.semantic.model_validator import revalidate_model
    from shared.semantic.table_analyzer import analyze_table
    from src.api._name_resolver import resolve_unique_name

    async for db in get_tenant_db(current_user.tenant_id):
        # Bug-8862: prove project -> model BEFORE taking the model lock.
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await acquire_model_definition_lock(db, model_id)  # Bug-7982 cross-family lock
        t = await _get_scoped_table(
            db, project_id, model_id, source_id, table_id, with_columns=True
        )
        if t.alias_of_table_id is not None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=(
                    "Apply classification to the canonical ModelTable; an "
                    "explicit alias cannot own dimensions or measures."
                ),
            )

        if body.changes is not None:
            if body.table_type is not None or body.overrides:
                raise HTTPException(status_code=422, detail="Explicit changes cannot be combined with automatic classification.")
            response = await _apply_explicit_classification(db, project_id, model_id, t, body.changes, request, current_user)
            await db.commit()
            return response

        analysis = analyze_table(t, await declared_join_key_column_ids(db, model_id))
        override_map = {o.column_id: o.role for o in body.overrides}

        role_map: dict[str, str] = {}
        for s in analysis.column_suggestions:
            role_map[s.column_id] = s.suggested_role
        for col_id, role in override_map.items():
            role_map[col_id] = role

        type_changing = bool(body.table_type) and body.table_type != t.table_type
        if type_changing:
            # Bug-8875 / Bug-10222: this is the second public table_type
            # writer; it performs the same complete transition as update_table
            # (alias-dependent guard, calendar registration or unbinding) and
            # revalidates the model once the whole mutation is applied. The 1.x
            # one-fact cap does not apply in 2.0 (FactGroups, migration 0233).
            await _assert_no_alias_dependents(db, t)
            await _assert_measures_allow_table_type(db, t, body.table_type)
            old_type = t.table_type
            t.table_type = body.table_type
            await db.flush()
            await _finish_table_type_change(db, t, old_type)

        col_by_id = {str(c.id): c for c in t.columns}
        col_ids = {c.id for c in t.columns}
        # Fields are found by the column they are built on, never by name.
        classified = set((await db.execute(
            select(Dimension.source_column_id).where(
                Dimension.model_id == model_id, Dimension.source_column_id.in_(col_ids),
            ).union(select(Measure.source_column_id).where(
                Measure.model_id == model_id, Measure.source_column_id.in_(col_ids),
            ))
        )).scalars().all())
        taken = {name.lower() for name in (await db.execute(
            select(Dimension.name).where(Dimension.model_id == model_id)
            .union(select(Measure.name).where(Measure.model_id == model_id))
        )).scalars().all()}
        physical_base = t.physical_name.split(".")[-1]

        changes: list[ClassificationChange] = []
        for col_id, role in role_map.items():
            col = col_by_id.get(col_id)
            if not col or col.id in classified or role not in ("dimension", "date_key", "measure"):
                continue
            if role == "measure" and (reason := measure_source_table_error(t)):
                if override_map.get(col_id) == "measure":
                    raise HTTPException(status_code=422, detail=reason)
                continue
            name = resolve_unique_name(col.column_name, t.alias or physical_base, physical_base, taken)
            taken.add(name.lower())
            changes.append(ClassificationChange(
                attribute_id=col.id, attribute_source="physical_column", role=role,
                name=name, display_name=col.column_name.replace("_", " ").title()[:FIELD_NAME_MAX_LENGTH],
            ))

        if changes:
            response = await _apply_explicit_classification(db, project_id, model_id, t, changes, request, current_user)
        else:
            response = ApplyClassificationResponse(dimensions_created=0, measures_created=0, table_type_applied=None)
            if type_changing:
                await revalidate_model(model_id, db, aggregates=False)
        await db.commit()
        response.table_type_applied = body.table_type
        return response


async def _apply_explicit_classification(
    db, project_id: UUID, model_id: UUID, table,
    changes: list[ClassificationChange], request: Request, current_user: CurrentUser,
) -> ApplyClassificationResponse:
    """Use the ordinary field owners inside the classification transaction."""
    from shared.schemas.pydantic_models import DimensionCreate, DimensionUpdate, MeasureCreate
    from shared.semantic.model_validator import revalidate_model
    from src.api.dimensions import create_dimension_in_session, delete_dimension_in_session, update_dimension_in_session
    from src.api.measures import create_measure_in_session, delete_measure_in_session
    from src.api.table_attributes import apply_physical_column_updates
    from src.dependencies.guard import evaluate_delete_impacts

    seen: set[tuple[str, UUID]] = set()
    resolved = []
    for change in changes:
        identity = (change.attribute_source, change.attribute_id)
        if identity in seen:
            raise HTTPException(status_code=422, detail="Each attribute may be classified only once per request.")
        seen.add(identity)
        if change.attribute_source == "physical_column":
            attribute = next((col for col in table.columns if col.id == change.attribute_id), None)
            predicate_measure = Measure.source_column_id == change.attribute_id
            predicate_dimension = Dimension.source_column_id == change.attribute_id
        else:
            attribute = (await db.execute(select(UserDefinedAttribute).where(
                UserDefinedAttribute.id == change.attribute_id, UserDefinedAttribute.table_id == table.id,
                UserDefinedAttribute.model_id == model_id,
            ))).scalar_one_or_none()
            predicate_measure = Measure.user_defined_attribute_id == change.attribute_id
            predicate_dimension = Dimension.user_defined_attribute_id == change.attribute_id
            if change.role == "ignore":
                raise HTTPException(status_code=422, detail="Use unclassified to remove a calculated field's classification.")
        if attribute is None:
            raise HTTPException(status_code=404, detail="Attribute not found on this table.")
        measures = list((await db.execute(select(Measure).where(Measure.model_id == model_id, predicate_measure))).scalars().all())
        dimensions = list((await db.execute(select(Dimension).where(Dimension.model_id == model_id, predicate_dimension))).scalars().all())
        if len(measures) > 1 or len(dimensions) > 1:
            raise HTTPException(status_code=409, detail="This attribute has several fields. Edit those fields in Measures or Dimensions before changing its classification.")
        resolved.append((change, attribute, measures, dimensions))

    deletions = []
    for change, _attribute, measures, dimensions in resolved:
        if change.role != "measure":
            deletions.extend(("measure", measure.id) for measure in measures)
        if change.role not in ("dimension", "date_key"):
            deletions.extend(("dimension", dimension.id) for dimension in dimensions)
    impact_approval = await evaluate_delete_impacts(
        db, current_user.tenant_id, project_id, model_id, deletions, request=request,
    )

    dimensions_created = measures_created = 0
    for change, attribute, measures, dimensions in resolved:
        # Every guard, impact acknowledgement and cleanup stays with its owner.
        if change.role != "measure":
            for measure in measures:
                await delete_measure_in_session(
                    db, project_id, model_id, measure.id, request, current_user, impact_approval=impact_approval,
                )
        if change.role not in ("dimension", "date_key"):
            for dimension in dimensions:
                await delete_dimension_in_session(
                    db, project_id, model_id, dimension.id, request, current_user, impact_approval=impact_approval,
                )

        if change.attribute_source == "physical_column":
            if change.role == "ignore":
                apply_physical_column_updates(attribute, {"is_hidden": True})
            elif change.role == "none" and not measures and not dimensions and attribute.is_hidden:
                # Only the existing ignore -> unclassified action unhides.
                # Reclassifying an already hidden field preserves its flag.
                apply_physical_column_updates(attribute, {"is_hidden": False})
            backing = {"source_table_id": table.id, "source_column_name": attribute.column_name}
        else:
            backing = {"user_defined_attribute_id": attribute.id}
        if change.role == "measure" and not measures:
            try:
                definition = MeasureCreate(
                    name=change.name, display_name=change.display_name, default_agg="sum", **backing,
                )
            except ValueError as exc:
                raise HTTPException(status_code=422, detail="Enter a valid name for the new measure.") from exc
            await create_measure_in_session(db, project_id, model_id, definition, current_user)
            measures_created += 1
        elif change.role in ("dimension", "date_key"):
            if dimensions:
                await update_dimension_in_session(db, project_id, model_id, dimensions[0].id, DimensionUpdate(
                    is_time_dim=change.role == "date_key",
                ), current_user)
            else:
                if not change.name:
                    raise HTTPException(status_code=422, detail="A name is required for the new dimension.")
                await create_dimension_in_session(db, project_id, model_id, DimensionCreate(
                    name=change.name, display_name=change.display_name, is_time_dim=change.role == "date_key", **backing,
                ), current_user)
                dimensions_created += 1
    await db.flush()
    await revalidate_model(model_id, db, aggregates=False)
    return ApplyClassificationResponse(dimensions_created=dimensions_created, measures_created=measures_created, table_type_applied=None)
