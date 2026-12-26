"""
Unified table attribute listing (physical + user-defined).
"""
from __future__ import annotations

import logging
from typing import Optional
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel
from sqlalchemy import or_, select

from shared.auth.project_access import load_scoped_record
from src.api._source_types import column_type, table_connector
from shared.db.models import (
    Dimension,
    HierarchyDefinition,
    HierarchyLevel,
    HierarchyLevelAttribute,
    Join,
    Measure,
    ModelColumn,
    ModelTable,
    UserDefinedAttribute,
    UserDefinedAttributeColumnRef,
)
from shared.db.session import get_tenant_db
from shared.schemas.pydantic_models import ModelColumnUpdate, TableAttributeResponse
from src.auth.forwarding import forward_token
from src.auth.middleware import CurrentUser, enforce_model_scope, forbid_embed_user
from src.auth.rbac import require_role
from src.api._model_lock import acquire_model_definition_lock
from src.api._column_helpers import (
    discover_model_table_columns,
    discovery_connection_revision,
    lock_discovery_connections,
)
from src.api._scope import ensure_model_in_project
from src.api._field_surface import bound_field_surface, require_target_surface
from src.api._uda_refs import assert_uda_deletable, blocking_join_names, compound_join_uses
from shared.semantic.join_population_auto_flag import auto_flag_safe_population_joins
from shared.type_family import resolve_source_scalar_type
from shared.semantic.model_validator import MEASURE_COLUMN_REFERENCES
from shared.schema_drift.comparison import drift_webhook_payload
from shared.schema_drift.remediation import (
    enrich_discovered_column_type,
    column_family_with_drift,
    link_discovered_alias_column,
    restore_discovered_columns,
)
from shared.webhooks.dispatcher import emit_webhook
from shared.semantic.model_table_alias import ModelTableAliasError

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/projects/{project_id}/models/{model_id}/tables/{table_id}",
    tags=["table-attributes"],
)


class ColumnSyncItem(BaseModel):
    column_name: str
    data_type: str
    is_nullable: bool = True
    # Bug-8618: the source catalogue's PRIMARY KEY membership, as discovered by
    # ``shared.source_introspection``. ``None`` means the payload does not
    # describe keys at all — either an older client, or a catalogue read that
    # failed — and the stored value is left untouched. It is NOT the same as
    # ``False``, which is a positive statement that the source has no such key.
    is_primary_key: Optional[bool] = None
    # A refresh request only; the server obtains proof from governed discovery.
    # A client value (including __database_default__) is never authoritative.
    source_collation: Optional[str] = None


class ScopedTableAttributeResponse(TableAttributeResponse):
    availability: dict | None = None


@router.get("/attributes", response_model=list[ScopedTableAttributeResponse])
async def list_table_attributes(
    project_id: UUID,
    model_id: UUID,
    table_id: UUID,
    persona_id: UUID | None = Query(default=None),
    fact_group_id: UUID | None = Query(default=None),
    model_persona: list[str] | None = Query(default=None),
    model_fact_group: list[str] | None = Query(default=None),
    expected_deployed_version_id: UUID | None = Query(default=None),
    current_user: CurrentUser = Depends(forbid_embed_user),
    _: None = require_role("modeler"),
) -> list[TableAttributeResponse]:
    enforce_model_scope(current_user, str(model_id), project_id=str(project_id))
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        surface = None
        if any((
            persona_id, fact_group_id, model_fact_group, model_persona, expected_deployed_version_id,
        )):
            surface = require_target_surface(await bound_field_surface(
                str(model_id), current_user, persona_id=str(persona_id) if persona_id else None,
                fact_group_id=str(fact_group_id) if fact_group_id else None,
                model_personas=model_persona, model_fact_groups=model_fact_group,
                expected_deployed_version_id=str(expected_deployed_version_id) if expected_deployed_version_id else None,
                include_target_availability=True,
            ), model_id=str(model_id), version_id=str(expected_deployed_version_id) if expected_deployed_version_id else None)

        table = await load_scoped_record(db, ModelTable, table_id, model_id=model_id)
        if table is None:
            raise HTTPException(status_code=404, detail="Model table not found")
        connector = await table_connector(db, table_id)
        columns = (await db.execute(
            select(ModelColumn).where(ModelColumn.model_table_id == table_id)
        )).scalars().all()
        udas = (await db.execute(
            select(UserDefinedAttribute).where(
                UserDefinedAttribute.model_id == model_id,
                UserDefinedAttribute.table_id == table_id,
            )
        )).scalars().all()

        physical = [
            TableAttributeResponse(
                kind="physical",
                id=c.id,
                table_id=table_id,
                name=c.column_name,
                alias_of_column_id=getattr(c, "alias_of_column_id", None),
                display_name=c.display_name,
                description=c.description,
                is_hidden=bool(c.is_hidden),
                hidden_reason=c.hidden_reason,
                is_primary_key=bool(c.is_primary_key),
                data_type=resolve_source_scalar_type(c.data_type, connector),
                is_user_defined=False,
                validated=None,
                validation_error=None,
            )
            for c in columns
        ]
        user_defined = [
            TableAttributeResponse(
                kind="user_defined",
                id=a.id,
                table_id=table_id,
                name=a.name,
                display_name=None,
                description=a.description,
                is_hidden=False,
                is_primary_key=False,
                data_type=a.output_data_type,
                is_user_defined=True,
                is_generated=bool(a.is_generated),
                expression=a.expression,
                validated=a.validated,
                validation_error=a.validation_error,
            )
            for a in udas
        ]
        attributes = sorted(physical + user_defined, key=lambda x: x.name.lower())
        if surface is None:
            return attributes
        verdicts = {(item["kind"], item["id"], item.get("table_id")): item for item in surface["targets"]}
        context = {key: surface.get(key) for key in ("model_id", "deployed_version_id", "persona_id", "fact_group_id")}
        return [ScopedTableAttributeResponse(**attribute.model_dump(), availability={
            **context,
            **verdicts.get(("column" if attribute.kind == "physical" else "user_defined_attribute",
                           str(attribute.id), str(table_id)), {
                "kind": "column" if attribute.kind == "physical" else "user_defined_attribute",
                "id": str(attribute.id), "table_id": str(table_id), "status": "unknown",
                "reason": "not_in_served_surface",
            }),
        }) for attribute in attributes]


def _sync_table_identity(table: ModelTable) -> tuple:
    return (table.source_id, table.physical_name, table.table_type, table.alias_of_table_id)


async def _sync_column_family(db, table: ModelTable, names: set[str]) -> list[ModelColumn]:
    try:
        return await column_family_with_drift(db, table, names)
    except ModelTableAliasError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/sync-columns", status_code=status.HTTP_204_NO_CONTENT)
async def sync_columns(
    project_id: UUID,
    model_id: UUID,
    table_id: UUID,
    body: list[ColumnSyncItem] | None = None,
    current_user: CurrentUser = Depends(forbid_embed_user),
    _: None = require_role("modeler"),
    request: Request = None,
) -> None:
    """Upsert ModelColumn records from a discovered schema.

    With no body, discover the registered table's columns in the query router.
    A list still supports callers that already supply discovered columns.

    Creates new columns and upgrades existing ``data_type="unknown"`` entries
    with the real type and refreshes decimal bounds through drift remediation.
    Source discovery can also restore a removed column under its existing ID.

    Bug-8618: also reconciles ``is_primary_key`` against the source. This is a
    RECONCILIATION, not a merge — when the payload states key membership
    (``True`` or ``False``) the source wins, including clearing a stored flag
    the source no longer backs. A stale ``True`` is what the pocket
    row-population proof reads as evidence that joining a table cannot
    duplicate rows, so keeping one the source has dropped would turn a
    forgone acceleration into a wrong number. A modeller declaring a key on a
    constraint-less view still does so through the column editor
    (``PATCH .../columns/{id}``); ``is_primary_key`` is simply re-asserted from
    the source whenever the schema is explicitly re-synced. When the payload
    omits the field (``None``) — an older client, or a catalogue read that
    failed — existing active columns keep their flag. Restored columns require
    current proof before retaining key membership.
    """
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        table = await load_scoped_record(db, ModelTable, table_id, model_id=model_id)
        if table is None:
            raise HTTPException(status_code=404, detail="Model table not found")

        identity = _sync_table_identity(table)
        verified: dict[str, dict] = {}
        needs_discovery = body is None or any(
            "source_collation" in item.model_fields_set
            for item in body
        ) or bool(await _sync_column_family(db, table, {item.column_name for item in body}))
        if needs_discovery:
            revision = await discovery_connection_revision(db, table, project_id=project_id)
            if revision is None:
                raise HTTPException(status_code=404, detail="Source connection not found")
            try:
                discovered = await discover_model_table_columns(
                    project_id=project_id, model_id=model_id, table_id=table.id,
                    bearer=forward_token(request), include_metadata=True,
                )
            except httpx.RequestError as exc:
                raise HTTPException(
                    status_code=503, detail="Source column discovery is unavailable. Retry the sync.",
                ) from exc
            # Only source discovery can prove collation or a removed column's return.
            verified = {column["column_name"]: column for column in discovered}
            if body is None:
                if not discovered:
                    raise HTTPException(status_code=422, detail={
                        "error_code": "NO_SOURCE_COLUMNS",
                        "message": "No columns found on the source table.",
                    })
                body = [ColumnSyncItem.model_validate(column) for column in discovered]

        await acquire_model_definition_lock(db, model_id)
        table = await load_scoped_record(db, ModelTable, table_id, populate_existing=True, model_id=model_id)
        if table is None or _sync_table_identity(table) != identity:
            raise HTTPException(status_code=409, detail="The registered table changed during sync. Retry the sync.")
        if needs_discovery:
            await lock_discovery_connections(db, project_id=project_id, revisions=(revision,))
            if await discovery_connection_revision(db, table, project_id=project_id) != revision:
                raise HTTPException(status_code=409, detail="The source connection changed during sync. Retry the sync.")

        existing_result = await db.execute(
            select(ModelColumn).where(ModelColumn.model_table_id == table_id)
            .execution_options(populate_existing=True)
        )
        existing = {c.column_name: c for c in existing_result.scalars().all()}
        family = await _sync_column_family(db, table, {item.column_name for item in body})
        if family and not needs_discovery:
            raise HTTPException(status_code=409, detail="Source columns changed during sync. Retry the sync.")

        drift_events = []
        repairing_names = {column.column_name for column in family}
        restoring_names = {column.column_name for column in family if column.drift_removed}
        for item in body:
            col = existing.get(item.column_name)
            proof = verified.get(item.column_name)
            if item.column_name in repairing_names:
                if proof is None:
                    continue
                item = ColumnSyncItem.model_validate(proof)
            refresh_collation = item.column_name in restoring_names or "source_collation" in item.model_fields_set
            collation = (proof or {}).get("source_collation", "__unknown__") if refresh_collation else None
            if col is not None and item.column_name not in restoring_names:
                if col.data_type == "unknown" and item.data_type != "unknown":
                    col.data_type = item.data_type
                    col.is_nullable = item.is_nullable
                else:
                    event = await enrich_discovered_column_type(
                        col, item.data_type, db, table=table,
                        repairing_attribute=item.column_name in repairing_names,
                    )
                    if event is not None:
                        drift_events.append(event)
                if item.is_primary_key is not None:
                    col.is_primary_key = item.is_primary_key
                if refresh_collation:
                    col.source_collation = collation
            elif col is None:
                col = ModelColumn(
                    model_table_id=table_id,
                    column_name=item.column_name,
                    data_type=item.data_type,
                    is_nullable=item.is_nullable,
                    is_primary_key=bool(item.is_primary_key),
                    source_collation=collation,
                )
            try:
                await link_discovered_alias_column(db, table, col)
            except ModelTableAliasError as exc:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc),
                ) from exc
            if item.column_name not in existing:
                db.add(col)
                existing[item.column_name] = col

        restored = [column for column in family if column.column_name in verified]
        if restored:
            verified_table_ids = {table.id} | {column.model_table_id for column in restored}
            await restore_discovered_columns(
                db, restored, model_id=model_id,
                discoveries={verified_table_id: verified for verified_table_id in verified_table_ids},
                tenant_slug=current_user.tenant_id,
            )

        # G4: source introspection is the one boundary that can refresh the
        # key proof used by the conservative population default. Scope the
        # pass to this table and only fill a genuinely absent participation
        # value; explicit modeller states (including ``undeclared``) remain
        # untouched. Unknown/ambiguous key metadata fails closed in the
        # helper, so a naming convention can never create a declaration.
        table_result = await db.execute(
            select(ModelTable).where(ModelTable.model_id == model_id)
        )
        model_tables = list(table_result.scalars().all())
        table_ids = {table.id for table in model_tables}
        column_result = (
            await db.execute(
                select(ModelColumn).where(ModelColumn.model_table_id.in_(table_ids))
            )
            if table_ids
            else None
        )
        model_columns = list(column_result.scalars().all()) if column_result is not None else []
        join_result = await db.execute(
            select(Join).where(Join.model_id == model_id)
        )
        auto_flag_safe_population_joins(
            join_result.scalars().all(),
            model_tables,
            model_columns,
            introspected_table_ids={table_id},
        )

        payload = drift_webhook_payload(model_id, drift_events) if drift_events else None
        await db.commit()
        if payload is not None:
            try:
                await emit_webhook(current_user.tenant_id, "schema_drift.detected", payload)
            except Exception:
                logger.exception("Failed to emit schema drift webhook for model %s", model_id)


def apply_physical_column_updates(col, updates: dict) -> None:
    """Apply the modeller's column metadata using the ordinary update policy."""
    if "is_hidden" in updates:
        updates["hidden_reason"] = "user" if updates["is_hidden"] else None
    for key, value in updates.items():
        setattr(col, key, value)


@router.patch(
    "/columns/{column_id}",
    response_model=TableAttributeResponse,
    dependencies=[require_role("modeler")],
)
async def update_physical_column(
    project_id: UUID,
    model_id: UUID,
    table_id: UUID,
    column_id: UUID,
    body: ModelColumnUpdate,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> TableAttributeResponse:
    """Update modeller-editable fields on a physical column.

    Phase 0 of the semantic-layer plan: lets the modeller set a friendly
    display name, write a business description, hide the column from the
    catalog, and declare primary keys consumed by generated LookML. The
    hidden flag drives the visibility cascade in Phase 1's gateway work.
    """
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await acquire_model_definition_lock(db, model_id)  # Bug-7982 cross-family lock
        table = await load_scoped_record(db, ModelTable, table_id, model_id=model_id)
        if table is None:
            raise HTTPException(status_code=404, detail="Model table not found")
        col = await load_scoped_record(db, ModelColumn, column_id, model_table_id=table_id)
        if col is None:
            raise HTTPException(status_code=404, detail="Physical column not found")

        updates = body.model_dump(exclude_unset=True)

        apply_physical_column_updates(col, updates)
        await db.commit()
        await db.refresh(col)

        return TableAttributeResponse(
            kind="physical",
            id=col.id,
            table_id=table_id,
            name=col.column_name,
            alias_of_column_id=getattr(col, "alias_of_column_id", None),
            display_name=col.display_name,
            description=col.description,
            is_hidden=col.is_hidden,
            hidden_reason=col.hidden_reason,
            is_primary_key=col.is_primary_key,
            data_type=await column_type(db, col),
            is_user_defined=False,
            validated=None,
            validation_error=None,
        )


@router.delete(
    "/attributes/{attribute_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[require_role("modeler")],
)
async def delete_table_attribute(
    project_id: UUID,
    model_id: UUID,
    table_id: UUID,
    attribute_id: UUID,
    kind: str = Query(default="physical", pattern="^(physical|user_defined)$"),
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> None:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await acquire_model_definition_lock(db, model_id)  # Bug-7982 cross-family lock
        table = await load_scoped_record(db, ModelTable, table_id, model_id=model_id)
        if table is None:
            raise HTTPException(status_code=404, detail="Model table not found")

        if kind == "user_defined":
            attr = await load_scoped_record(db, UserDefinedAttribute, attribute_id, model_id=model_id, table_id=table_id)
            if attr is None:
                raise HTTPException(status_code=404, detail="User-defined attribute not found")
            # Bug-1505 / F-016-08: the AttributesTab Delete button reaches this
            # endpoint. It must apply the SAME reference guard as the direct REST
            # delete and the hierarchy delete path — including HierarchyLevel /
            # HierarchyLevelAttribute references — so a generated UDA that keys a
            # hierarchy level cannot be deleted out from under it.
            await assert_uda_deletable(db, model_id=model_id, attribute_id=attribute_id)
            await db.delete(attr)
            await db.commit()
            return

        col = await load_scoped_record(db, ModelColumn, attribute_id, model_table_id=table_id)
        if col is None:
            raise HTTPException(status_code=404, detail="Physical attribute not found")

        # Deleting a canonical column also cascades to its id-linked alias
        # columns. Protect their authored references before that cascade runs.
        deleted_column_ids = select(ModelColumn.id).where(
            or_(
                ModelColumn.id == attribute_id,
                ModelColumn.alias_of_column_id == attribute_id,
            )
        )
        dim_result = await db.execute(
            select(Dimension.name).where(
                Dimension.model_id == model_id,
                Dimension.source_column_id.in_(deleted_column_ids),
            )
        )
        # A measure holds a column as its source and as each column reference
        # the validator reads; the foreign keys would clear those silently.
        meas_result = await db.execute(
            select(Measure.name).where(
                Measure.model_id == model_id,
                or_(*(
                    getattr(Measure, reference).in_(deleted_column_ids)
                    for reference in ("source_column_id", *MEASURE_COLUMN_REFERENCES)
                )),
            )
        )
        join_result = await db.execute(
            select(Join).where(
                Join.model_id == model_id,
                or_(
                    Join.left_column_id.in_(deleted_column_ids),
                    Join.right_column_id.in_(deleted_column_ids),
                ),
            )
        )
        # Bug-7199: resolve the UDA names so the error message names
        # the blocking user-defined attributes, not just "dependencies exist".
        uda_ref_result = await db.execute(
            select(UserDefinedAttribute.name)
            .join(
                UserDefinedAttributeColumnRef,
                UserDefinedAttributeColumnRef.attribute_id == UserDefinedAttribute.id,
            )
            .where(
                UserDefinedAttributeColumnRef.column_id.in_(deleted_column_ids),
                UserDefinedAttribute.model_id == model_id,
            )
        )
        # Bug-7792: Bug-1505 added the hierarchy-level guard to the UDA delete
        # path (via ``assert_uda_deletable``) but NOT here, on the physical
        # column path. HierarchyLevel.key_attribute_id / HierarchyLevelAttribute
        # are polymorphic UUIDs with no FK, so deleting a physical column that
        # keys a level succeeds and leaves a dangling key_attribute_id (silent
        # model corruption). Detect both the key reference and the
        # display/filter-attribute reference, scoped to ``physical_column``.
        level_key_result = await db.execute(
            select(HierarchyDefinition.name, HierarchyLevel.name)
            .join(HierarchyLevel, HierarchyLevel.hierarchy_id == HierarchyDefinition.id)
            .where(
                HierarchyDefinition.model_id == model_id,
                HierarchyLevel.key_attribute_source == "physical_column",
                HierarchyLevel.key_attribute_id.in_(deleted_column_ids),
            )
        )
        level_attr_result = await db.execute(
            select(HierarchyDefinition.name, HierarchyLevel.name)
            .join(HierarchyLevel, HierarchyLevel.hierarchy_id == HierarchyDefinition.id)
            .join(
                HierarchyLevelAttribute,
                HierarchyLevelAttribute.level_id == HierarchyLevel.id,
            )
            .where(
                HierarchyDefinition.model_id == model_id,
                HierarchyLevelAttribute.attribute_source == "physical_column",
                HierarchyLevelAttribute.attribute_id.in_(deleted_column_ids),
            )
        )

        dim_refs = [r[0] for r in dim_result.fetchall()]
        meas_refs = [r[0] for r in meas_result.fetchall()]
        joins = list(join_result.scalars().all())
        column_ids = set((await db.execute(deleted_column_ids)).scalars().all())
        joins.extend(await compound_join_uses(
            db, model_id=model_id, kind="physical", attribute_ids=column_ids,
        ))
        join_refs = await blocking_join_names(db, joins)
        uda_refs = [r[0] for r in uda_ref_result.fetchall() if r[0]]
        level_refs = sorted({f"{h}.{lvl}" for h, lvl in level_key_result.fetchall()})
        level_attr_refs = sorted(
            {f"{h}.{lvl}" for h, lvl in level_attr_result.fetchall()}
        )
        if dim_refs or meas_refs or join_refs or uda_refs or level_refs or level_attr_refs:
            refs = []
            if dim_refs:
                refs.append(f"dimensions: {', '.join(dim_refs)}")
            if meas_refs:
                refs.append(f"measures: {', '.join(meas_refs)}")
            if join_refs:
                refs.append(f"joins: {', '.join(join_refs)}")
            if uda_refs:
                refs.append(f"user-defined attributes: {', '.join(uda_refs)}")
            if level_refs:
                refs.append(f"hierarchy levels (key): {', '.join(level_refs)}")
            if level_attr_refs:
                refs.append(
                    f"hierarchy levels (attribute): {', '.join(level_attr_refs)}"
                )
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Cannot delete physical attribute; it is referenced by {'; '.join(refs)}",
            )

        await db.delete(col)
        await db.commit()
