"""Schema drift auto-remediation.

Called after SchemaChangeEvent rows are written. Applies automatic corrective
actions based on the change type:

  column_added     — auto-create a hidden ModelColumn (non-breaking discovery)
  column_removed   — mark the column drift_removed=True, invalidate any
                     dimensions/measures backed by it, raise a ModelAlert
  type_changed     — update the stored data_type; if the new type is
                     incompatible with a measure's aggregation, invalidate it
                     and raise a ModelAlert; every field that reads the column
                     outdates its aggregates, whether it still fits or not
"""
from __future__ import annotations

import logging
import re
import uuid
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

from sqlalchemy import func, inspect, or_, select
from sqlalchemy.exc import MultipleResultsFound
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from shared.connection_scope import resolve_endpoint_connection
from shared.db.models import (
    DataSource,
    Dimension,
    Measure,
    Model,
    ModelAlert,
    ModelColumn,
    ModelTable,
    ProjectConnection,
    SchemaChangeEvent,
    UserDefinedAttribute,
    UserDefinedAttributeColumnRef,
)
from shared.schema_drift.comparison import (
    critical_columns_by_table, diff_schemas, is_legacy_precision_metadata,
    measure_type_drift_reason,
)
from shared.schema_drift.artifact_invalidation import (
    invalidate_dependent_materialisations,
)
from shared.semantic.calendar_key_expressions import cast_calendar_key, is_uncast_calendar_key
from shared.semantic.model_table_alias import (
    ModelTableAliasError,
    validate_alias_identity,
    validate_calendar_companion,
)
from shared.semantic.uda_validation import (
    operand_types_match_source, probe_uda_expression, validate_uda_expression,
)

logger = logging.getLogger(__name__)

_UDA_TYPE_UNVERIFIED = "The source column types could not be verified for this calculated attribute."

def _adds_decimal_bounds(old_type: str, new_type: str) -> bool:
    """Recognize bounds to refresh, without assuming a metadata-only change."""
    if old_type.strip().lower() not in {"numeric", "decimal", "number"}:
        return False
    match = re.fullmatch(r"(?:numeric|decimal|number)\s*\(\s*([1-9]\d*)\s*,\s*(-?\d+)\s*\)",
                         new_type.strip(), re.IGNORECASE)
    return match is not None


async def enrich_discovered_column_type(
    column: ModelColumn, data_type: str, db: AsyncSession, *, table: ModelTable,
    repairing_attribute: bool = False,
) -> SchemaChangeEvent | None:
    """Enrich legacy exact types or remediate a verified type change during sync.

    Snowflake/SQL Server legacy bare types omitted catalogue bounds; record them
    without drift. A bare PostgreSQL numeric can be truly unbounded, so its
    narrowing uses the normal drift/alert/materialisation path. The caller holds
    the model definition lock and owns the transaction. Retrying an attribute
    also reconciles other type changes on its verified operands.
    """
    if column.data_type.casefold() == data_type.casefold() or not (
        repairing_attribute or _adds_decimal_bounds(column.data_type, data_type)
    ):
        return
    source_type = await db.scalar(
        select(ProjectConnection.connection_type)
        .join(DataSource, DataSource.project_connection_id == ProjectConnection.id)
        .join(Model, Model.id == DataSource.model_id)
        .where(
            DataSource.id == table.source_id,
            DataSource.model_id == table.model_id,
            ProjectConnection.project_id == Model.project_id,
        )
    )
    if is_legacy_precision_metadata(column.data_type, data_type, source_type):
        column.data_type = data_type
        return
    critical = await critical_columns_by_table(table.model_id, db)
    events = diff_schemas(
        table, {column.column_name: column.data_type}, {column.column_name: data_type},
        critical.get(table.id, set()),
    )
    db.add_all(events)
    await db.flush()
    await apply_remediation(table.model_id, events, db)
    return events[0]


async def acknowledge_schema_change_event(
    db: AsyncSession, event: SchemaChangeEvent
) -> bool:
    """Acknowledge one drift event and resolve the open alerts it raised.

    The single owner of "acknowledging a schema change" for every route that
    offers it: the tenant-admin drift console and the Builder's model-scoped
    Schema Changes panel (Bug-8873 - the Builder route set only the timestamp
    and left the linked ModelAlert open). Remediation raises one alert per
    event with ``related_object_type="schema_change_event"``; acknowledging the
    event is what closes it.

    Returns False, changing nothing, when the event is already acknowledged.
    The caller has already proven the event is in scope, and commits.
    """
    if event.acknowledged_at is not None:
        return False
    now = datetime.now(timezone.utc)
    event.acknowledged_at = now
    alerts = await db.execute(
        select(ModelAlert).where(
            ModelAlert.related_object_type == "schema_change_event",
            ModelAlert.related_object_id == event.id,
            ModelAlert.resolved_at.is_(None),
            ModelAlert.dismissed_at.is_(None),
        )
    )
    for alert in alerts.scalars().all():
        alert.resolved_at = now
    return True


async def apply_remediation(
    model_id: object,
    events: Sequence[SchemaChangeEvent],
    db: AsyncSession,
) -> None:
    """Apply remediation for a batch of drift events on one model.

    F-012-01: after invalidating the dependent semantic objects (dimensions /
    measures), also make every physical materialisation that depends on them
    non-routable in the SAME transaction. Otherwise the matcher keeps serving
    old aggregate/pocket rows after a breaking source change — silent
    wrong-number exposure.
    """
    if not events:
        return

    # F-012-01: accumulate the semantic objects invalidated this run so the
    # dependent-materialisation resolver can trip the canonical non-routable
    # flags on aggregates/pockets before the caller commits.
    invalidated_measure_ids: set = set()
    previous_types: dict = {}
    table_ids: set = set()  # model tables with a removed or retyped column

    for event in events:
        change_type = event.change_type
        detail = event.detail or {}

        if change_type == "column_added":
            await _handle_added(event, detail, db)
        elif change_type == "column_removed":
            await _handle_removed(
                model_id, event, detail, db,
                invalidated_measure_ids=invalidated_measure_ids,
                table_ids=table_ids,
            )
        elif change_type == "type_changed":
            await _handle_type_changed(
                model_id, event, detail, db, previous_types=previous_types, table_ids=table_ids,
            )

    # The editable model's fields are revalidated; they do not choose what stops serving.
    if previous_types:
        await _recheck_retyped_readers(model_id, db, previous_types)
    if invalidated_measure_ids:
        from shared.semantic.model_validator import recheck_calculated_dependents

        await recheck_calculated_dependents(model_id, db, invalidated_measure_ids)

    # Fable R1: use the canonical ``is_breaking`` flag already computed and
    # persisted by the shared ``diff_schemas`` rather than re-deriving
    # "breaking" locally inside each handler. The canonical flag covers EVERY
    # breaking case (dimension-backed type changes, not only numeric-agg measure
    # incompatibility), and aligns with what the webhook/alert/sweep log report.
    has_breaking_event = any(getattr(e, "is_breaking", False) for e in events)

    # F-012-01, Bug-17372: every stored result built from a changed table stops serving.
    await invalidate_dependent_materialisations(
        model_id, db,
        table_ids=table_ids,
        has_breaking_event=has_breaking_event,
        reason="Source schema drift changed a table this result was built from.",
    )


async def _resolve_model_table(model_id: object, event: SchemaChangeEvent, db: AsyncSession):
    """Resolve the exact registration compared by the detector.

    Several registrations can share both a source and physical table name.
    Legacy events without an ID are safe only when that lookup is unique.
    Never repair an arbitrary registration on an ambiguous match.
    """
    stmt = select(ModelTable).where(
        ModelTable.model_id == model_id,
        ModelTable.physical_name == event.table_name,
    )
    source_id = getattr(event, "source_id", None)
    if source_id is not None:
        stmt = stmt.where(ModelTable.source_id == source_id)
    table_id = (event.detail or {}).get("model_table_id")
    if table_id is not None:
        stmt = stmt.where(ModelTable.id == uuid.UUID(str(table_id)))
    result = await db.execute(stmt)
    try:
        return result.scalar_one_or_none()
    except MultipleResultsFound as exc:
        raise ValueError(
            f"Schema drift event for {event.table_name!r} matches multiple model "
            "table registrations but has no model_table_id; run a new schema check."
        ) from exc


async def _handle_added(
    event: SchemaChangeEvent,
    detail: dict,
    db: AsyncSession,
) -> None:
    col_name = detail.get("column_name", "")
    data_type = detail.get("data_type", "text")

    # Find the ModelTable for this event
    if event.source_id is None:
        return

    table = await _resolve_model_table(event.model_id, event, db)
    if table is None:
        return

    # Skip if already catalogued
    existing = await db.execute(
        select(ModelColumn).where(
            ModelColumn.model_table_id == table.id,
            ModelColumn.column_name == col_name,
        )
    )
    existing_column = existing.scalar_one_or_none()
    if existing_column is not None:
        await link_discovered_alias_column(db, table, existing_column)
        return

    new_col = ModelColumn(
        id=uuid.uuid4(),
        model_table_id=table.id,
        column_name=col_name,
        display_name=col_name,
        data_type=data_type,
        is_hidden=True,
        is_nullable=True,
        drift_removed=False,
    )
    await link_discovered_alias_column(db, table, new_col)
    db.add(new_col)
    logger.info(
        "Schema drift: auto-created hidden column %s on table %s (model %s)",
        col_name, event.table_name, event.model_id,
    )


async def calendar_companion_spine(
    db: AsyncSession, table: ModelTable, *, require_link: bool = True,
) -> ModelTable | None:
    """Resolve an independent calendar occurrence without treating it as a join-only alias."""
    if table.table_type != "dim_detail" or table.alias_of_table_id is not None:
        return None
    # Discovery must not infer ownership just from a shared physical name.
    # Calendar reconciliation can also initialise a previously unlinked copy.
    query = select(ModelTable).where(
        ModelTable.model_id == table.model_id,
        ModelTable.source_id == table.source_id,
        ModelTable.physical_name == table.physical_name,
        ModelTable.calendar_table_id == table.calendar_table_id,
        ModelTable.table_type == "calendar",
        ModelTable.alias_of_table_id.is_(None),
    )
    if require_link:
        copied = aliased(ModelColumn)
        query = query.where(ModelTable.id.in_(
            select(ModelColumn.model_table_id).join(copied, copied.alias_of_column_id == ModelColumn.id)
            .where(copied.model_table_id == table.id)
        ))
    try:
        return (await db.execute(query)).scalar_one_or_none()
    except MultipleResultsFound as exc:
        raise ModelTableAliasError("calendar companion has multiple canonical tables") from exc


async def canonical_alias_column(
    db: AsyncSession, table: ModelTable, column_name: str,
) -> tuple[ModelTable, ModelColumn | None]:
    """Look up the physical leaf within the alias's declared canonical table."""
    canonical = (await db.execute(select(ModelTable).where(
        ModelTable.id == table.alias_of_table_id,
        ModelTable.model_id == table.model_id,
    ))).scalar_one_or_none()
    validate_alias_identity(table, canonical)
    source = (await db.execute(select(ModelColumn).where(
        ModelColumn.model_table_id == canonical.id,
        ModelColumn.column_name == column_name,
    ))).scalar_one_or_none()
    return canonical, source


def copy_registered_column(
    column: ModelColumn, table_id: uuid.UUID, *, source_column_id: uuid.UUID | None = None,
) -> ModelColumn:
    """Copy the physical column metadata to another occurrence."""
    return ModelColumn(
        id=uuid.uuid4(),
        model_table_id=table_id,
        alias_of_column_id=source_column_id,
        column_name=column.column_name,
        display_name=column.display_name,
        description=column.description,
        data_type=column.data_type,
        is_hidden=bool(column.is_hidden),
        hidden_reason=column.hidden_reason,
        is_nullable=column.is_nullable,
        is_primary_key=bool(column.is_primary_key),
        cardinality_estimate=column.cardinality_estimate,
        drift_removed=bool(column.drift_removed),
        source_collation=column.source_collation,
    )


async def link_discovered_alias_column(
    db: AsyncSession, table: ModelTable, column: ModelColumn,
) -> None:
    """Keep a discovered column present on its canonical and alias occurrences.

    An independent calendar companion links each column to its calendar
    spine's column, so the copy keeps the original column identity.
    """
    canonical, source = table, column
    if table.alias_of_table_id is not None:
        canonical, source = await canonical_alias_column(db, table, column.column_name)
    else:
        spine = await calendar_companion_spine(db, table)
        if spine is not None:
            canonical = spine
            source = (await db.execute(select(ModelColumn).where(
                ModelColumn.model_table_id == canonical.id,
                ModelColumn.column_name == column.column_name,
            ))).scalar_one_or_none()

    if canonical is not table:
        if source is None:
            if column.alias_of_column_id is not None:
                raise ModelTableAliasError("alias column no longer has a canonical source column")
            source = copy_registered_column(column, canonical.id)
            db.add(source)
            await db.flush([source])
        _link_column_copy(column, source)
        if table.alias_of_table_id is None and source.is_hidden and not column.is_hidden:
            column.is_hidden, column.hidden_reason = True, source.hidden_reason
        if source.data_type == "unknown" and column.data_type != "unknown":
            source.data_type = column.data_type
            source.is_nullable = column.is_nullable

    aliases = (await db.execute(select(ModelTable).where(
        ModelTable.model_id == canonical.model_id,
        ModelTable.alias_of_table_id == canonical.id,
        ModelTable.id != table.id,
    ))).scalars().all()
    if not aliases:
        return
    state = inspect(source)
    if state.transient or state.pending:
        db.add(source)
        await db.flush([source])
    copies = {
        copy.model_table_id: copy for copy in (await db.execute(
            select(ModelColumn).where(
                ModelColumn.model_table_id.in_([alias.id for alias in aliases]),
                ModelColumn.column_name == source.column_name,
            )
        )).scalars().all()
    }
    for alias in aliases:
        validate_alias_identity(alias, canonical)
        copy = copies.get(alias.id)
        if copy is None:
            db.add(copy_registered_column(source, alias.id, source_column_id=source.id))
        else:
            _link_column_copy(copy, source)


def _link_column_copy(copy: ModelColumn, source: ModelColumn) -> None:
    if copy.alias_of_column_id not in (None, source.id):
        raise ModelTableAliasError("alias column is linked to a different canonical column")
    copy.alias_of_column_id = source.id
    if copy.data_type == "unknown" and source.data_type != "unknown":
        copy.data_type = source.data_type
        copy.is_nullable = source.is_nullable


async def pending_drift_attribute_columns(
    db: AsyncSession, model_id: uuid.UUID, column_ids: set[uuid.UUID],
) -> set[uuid.UUID]:
    """Find columns used by attributes awaiting a successful restoration proof."""
    if not column_ids:
        return set()
    return set((await db.scalars(
        select(UserDefinedAttributeColumnRef.column_id)
        .join(UserDefinedAttribute, UserDefinedAttribute.id == UserDefinedAttributeColumnRef.attribute_id)
        .where(
            UserDefinedAttributeColumnRef.column_id.in_(column_ids),
            UserDefinedAttribute.model_id == model_id,
            UserDefinedAttribute.validated.is_(False),
            UserDefinedAttribute.validation_error == _UDA_TYPE_UNVERIFIED,
        )
    )).all())


async def _recheck_retyped_readers(
    model_id: object, db: AsyncSession, previous_types: dict,
) -> None:
    """Revalidate the editable model's fields that read retyped columns, directly or through
    an attribute, recording which no longer fit."""
    from shared.semantic.model_validator import recheck_drift_fields

    column_ids = set(previous_types)
    attribute_ids = set((await db.scalars(
        select(UserDefinedAttributeColumnRef.attribute_id)
        .join(UserDefinedAttribute, UserDefinedAttribute.id == UserDefinedAttributeColumnRef.attribute_id)
        .where(
            UserDefinedAttributeColumnRef.column_id.in_(column_ids),
            UserDefinedAttribute.model_id == model_id,
        )
    )).all())
    await recheck_drift_fields(
        model_id, db, column_ids=column_ids, attribute_ids=attribute_ids,
        previous_types=previous_types,
    )


async def column_family_with_drift(
    db: AsyncSession, table: ModelTable, names: set[str],
) -> list[ModelColumn]:
    """Find occurrences of requested leaves with drift in their alias family."""
    if not names:
        return []
    spine = await calendar_companion_spine(db, table)
    canonical_id = spine.id if spine is not None else table.alias_of_table_id or table.id
    occurrences = (ModelTable.id == canonical_id) | (ModelTable.alias_of_table_id == canonical_id)
    if spine is not None or table.table_type == "calendar":
        # Independent companions register only a subset of the calendar.
        # Follow existing column links, never a shared physical name alone.
        original = aliased(ModelColumn)
        occurrences |= ModelTable.alias_of_table_id.is_(None) & ModelColumn.alias_of_column_id.in_(
            select(original.id).where(
                original.model_table_id == canonical_id, original.column_name.in_(names),
            )
        )
    rows = (await db.execute(
        select(ModelTable, ModelColumn)
        .join(ModelColumn, ModelColumn.model_table_id == ModelTable.id)
        .where(
            ModelTable.model_id == table.model_id,
            occurrences,
            ModelColumn.column_name.in_(names),
        )
        .execution_options(populate_existing=True)
    )).all()
    pending = await pending_drift_attribute_columns(db, table.model_id, {column.id for _, column in rows})
    affected_names = {
        column.column_name for _, column in rows if column.drift_removed or column.id in pending
    }
    if not affected_names:
        return []
    canonical = {
        column.column_name: (occurrence, column)
        for occurrence, column in rows if occurrence.id == canonical_id
    }
    family: list[ModelColumn] = []
    for occurrence, column in rows:
        if column.column_name not in affected_names:
            continue
        if occurrence.id == canonical_id:
            if table.alias_of_table_id is not None:
                validate_alias_identity(table, occurrence)
            family.append(column)
            continue
        parent, source = canonical.get(column.column_name, (None, None))
        if occurrence.alias_of_table_id is None:
            validate_calendar_companion(
                occurrence, [column], {str(canonical_id): parent},
                {str(source.id): source} if source is not None else {},
            )
            family.append(column)
        elif occurrence.id == table.id:
            validate_alias_identity(table, parent or await db.get(ModelTable, canonical_id))
            if column.alias_of_column_id is not None and (
                source is None or column.alias_of_column_id != source.id
            ):
                raise ModelTableAliasError("alias column does not copy its canonical column")
            family.append(column)
        elif source is not None and column.alias_of_column_id == source.id:
            validate_alias_identity(occurrence, parent)
            family.append(column)
    affected_names = {
        column.column_name for column in family if column.drift_removed or column.id in pending
    }
    return [column for column in family if column.column_name in affected_names]


async def _present_uda_column_ids(db: AsyncSession, uda_id: uuid.UUID) -> set[uuid.UUID]:
    """Return the complete registered dependency set if every column is present."""
    ref_ids = (
        await db.execute(
            select(UserDefinedAttributeColumnRef.column_id).where(
                UserDefinedAttributeColumnRef.attribute_id == uda_id
            )
        )
    ).scalars().all()
    if not ref_ids:
        # A UDA with no resolved column refs cannot be proven healthy here.
        return set()
    canonical = aliased(ModelColumn)
    col_rows = (
        await db.execute(
            select(ModelColumn.id, ModelColumn.drift_removed | func.coalesce(canonical.drift_removed, False))
            .outerjoin(canonical, ModelColumn.alias_of_column_id == canonical.id)
            .where(ModelColumn.id.in_(ref_ids))
        )
    ).all()
    # Every referenced column must still exist as a ModelColumn row...
    if {cid for cid, _dr in col_rows} != set(ref_ids):
        return set()
    # ...and none may be flagged drift_removed.
    return set(ref_ids) if all(not drift_removed for _cid, drift_removed in col_rows) else set()


async def restore_discovered_columns(
    db: AsyncSession,
    columns: Sequence[ModelColumn],
    *,
    model_id: uuid.UUID,
    discoveries: Mapping[uuid.UUID, Mapping[str, Mapping[str, Any]]],
    invalidated_uda_ids: set | frozenset = frozenset(),
    tenant_slug: str | None = None,
) -> None:
    """Restore source-verified columns in place under the model and connection locks.

    Apply the current metadata to every supplied occurrence of a returned
    column. Repair dependent fields in the same write.
    """
    previous_types = {column.id: column.data_type for column in columns}
    restoring = any(column.drift_removed for column in columns)
    for column in columns:
        proof = discoveries[column.model_table_id][column.column_name]
        column.drift_removed = False
        column.data_type = proof["data_type"]
        column.is_nullable = proof.get("is_nullable", True)
        column.source_collation = proof.get("source_collation", "__unknown__")
    if not columns and not invalidated_uda_ids:
        return
    if restoring:
        await _reconcile_restored_table_keys(db, discoveries)
    await db.flush()
    restored_ids = set(previous_types)
    affected_uda_ids = await _restore_drift_attributes(
        db, model_id, restored_ids, invalidated_uda_ids, discoveries=discoveries, tenant_slug=tenant_slug,
    )

    from shared.semantic.model_validator import reconcile_drift_field_validity

    await reconcile_drift_field_validity(
        model_id, db, column_ids=restored_ids,
        attribute_ids=affected_uda_ids | invalidated_uda_ids, previous_types=previous_types,
    )


async def _reconcile_restored_table_keys(
    db: AsyncSession, discoveries: Mapping[uuid.UUID, Mapping[str, Mapping[str, Any]]],
) -> None:
    if not discoveries:
        return
    rows = (await db.scalars(select(ModelColumn).where(
        ModelColumn.model_table_id.in_(discoveries),
    ))).all()
    active_names: dict[uuid.UUID, set[str]] = {}
    for column in rows:
        if not column.drift_removed:
            active_names.setdefault(column.model_table_id, set()).add(column.column_name)
    keys_by_table = {
        table_id: {name for name, proof in discovery.items() if proof.get("is_primary_key") is True}
        for table_id, discovery in discoveries.items()
    }
    # Clearing only the returned member of a composite key would turn its
    # surviving sibling into a false single-column uniqueness proof.
    for column in rows:
        keys = keys_by_table[column.model_table_id]
        column.is_primary_key = (
            column.column_name in keys and keys.issubset(active_names.get(column.model_table_id, set()))
        )


async def _restore_drift_attributes(
    db: AsyncSession, model_id: uuid.UUID, restored_ids: set[uuid.UUID], invalidated_uda_ids: set | frozenset,
    *, discoveries: Mapping[uuid.UUID, Mapping[str, Mapping[str, Any]]],
    tenant_slug: str | None,
) -> set[uuid.UUID]:
    """Find affected attributes and clear eligible drift-owned errors."""
    if not restored_ids:
        return set()
    candidate_result = await db.execute(
        select(UserDefinedAttribute)
        .join(
            UserDefinedAttributeColumnRef,
            UserDefinedAttributeColumnRef.attribute_id == UserDefinedAttribute.id,
        )
        .where(
            UserDefinedAttribute.model_id == model_id,
            UserDefinedAttributeColumnRef.column_id.in_(restored_ids),
        )
        .distinct()
        .execution_options(populate_existing=True)
    )
    affected = set()
    for uda in candidate_result.scalars().unique():
        affected.add(uda.id)
        if uda.validated or uda.id in invalidated_uda_ids:
            # Invalidated elsewhere in this same sweep; do not undo it.
            continue
        err = uda.validation_error or ""
        if err != _UDA_TYPE_UNVERIFIED and not (err.startswith("Source column '") and "no longer exists" in err):
            # Not a schema-drift removal invalidation — leave it.
            continue
        ref_ids = await _present_uda_column_ids(db, uda.id)
        if not ref_ids:
            continue
        if await _verify_restored_attribute(db, uda, ref_ids, discoveries.get(uda.table_id, {}), tenant_slug):
            uda.validated = True
            uda.validation_error = None
            logger.info(
                "Schema drift: UDA %s revalidated after its source column(s) "
                "returned to model %s",
                uda.id, uda.model_id,
            )
        else:
            uda.validation_error = _UDA_TYPE_UNVERIFIED
    return affected


async def _verify_restored_attribute(
    db: AsyncSession, uda: UserDefinedAttribute, ref_ids: set[uuid.UUID],
    discovery: Mapping[str, Mapping[str, Any]], tenant_slug: str | None,
) -> bool:
    """Check the expression's operands and result type against the source."""
    table = await db.get(ModelTable, uda.table_id, populate_existing=True)
    if table is None or table.model_id != uda.model_id:
        return False
    columns = (await db.scalars(
        select(ModelColumn).where(ModelColumn.model_table_id == table.id)
        .execution_options(populate_existing=True)
    )).all()
    siblings = (await db.scalars(
        select(UserDefinedAttribute).where(UserDefinedAttribute.table_id == table.id)
    )).all()
    try:
        validation = validate_uda_expression(
            uda, table=table, siblings=siblings,
            columns_by_name={column.column_name: column for column in columns},
        )
    except ValueError:
        return False
    if set(validation.referenced_column_ids) != ref_ids:
        return False
    if not operand_types_match_source(validation, discovery):
        return False
    model = await db.get(Model, table.model_id)
    source = await db.get(DataSource, table.source_id, populate_existing=True)
    if model is None or source is None or source.model_id != model.id:
        return False
    try:
        connection = await resolve_endpoint_connection(db, source, expected_project_id=model.project_id)
    except ValueError:
        return False
    expression = validation.expanded_expression or uda.expression
    # Older calendar keys omitted the cast. Match the complete saved formula
    # before adding one, then save it only after the source confirms its type.
    needs_cast = (
        uda.is_generated and uda.output_data_type == "integer" and is_uncast_calendar_key(uda.expression)
    )
    result = await probe_uda_expression(
        db, physical_name=table.physical_name, connection=connection,
        expression=cast_calendar_key(expression) if needs_cast else expression,
        referenced_column_types=validation.referenced_column_types, tenant_slug=tenant_slug, sample=False,
        expected_output_type=uda.output_data_type,
    )
    if result.success and needs_cast:
        uda.expression = cast_calendar_key(uda.expression)
    return result.success


async def _handle_removed(
    model_id: object,
    event: SchemaChangeEvent,
    detail: dict,
    db: AsyncSession,
    *,
    invalidated_measure_ids: set,
    table_ids: set,
) -> None:
    from shared.semantic.model_validator import disabled_import_measure_reason

    col_name = detail.get("column_name", "")

    # Find the ModelTable (scoped by source — Bug-7886)
    table = await _resolve_model_table(model_id, event, db)
    if table is None:
        return

    # Find the ModelColumn
    col_result = await db.execute(
        select(ModelColumn).where(
            ModelColumn.model_table_id == table.id,
            ModelColumn.column_name == col_name,
        )
    )
    col = col_result.scalar_one_or_none()
    if col is None:
        return

    col.drift_removed = True
    table_ids.add(table.id)
    invalid_reason = (
        f"Source column '{col_name}' was removed from table '{event.table_name}'."
    )

    # Invalidate dimensions backed by this column
    dims_result = await db.execute(
        select(Dimension).where(
            Dimension.model_id == model_id,
            Dimension.source_column_id == col.id,
        )
    )
    for dim in dims_result.scalars().all():
        dim.is_invalid = True
        dim.invalid_reason = invalid_reason

    # Invalidate measures backed by this column, including as their
    # semi-additive account column or date column.
    meas_result = await db.execute(
        select(Measure).where(
            Measure.model_id == model_id,
            or_(
                Measure.source_column_id == col.id,
                Measure.semi_additive_account_column_id == col.id,
                Measure.resolved_date_col_id == col.id,
                Measure.date_dimension_column_id == col.id,
            ),
        )
    )
    for meas in meas_result.scalars().all():
        meas.invalid_reason = disabled_import_measure_reason(meas) or invalid_reason
        meas.is_invalid = True
        # The draft calculations over it are revalidated after the batch.
        invalidated_measure_ids.add(meas.id)

    # Create a ModelAlert (category=schema_drift, severity=error)
    alert = ModelAlert(
        id=uuid.uuid4(),
        model_id=model_id,  # type: ignore[arg-type]
        severity="error",
        category="schema_drift",
        title=f"Column removed: {col_name}",
        detail=invalid_reason,
        related_object_type="schema_change_event",
        related_object_id=event.id,
    )
    db.add(alert)
    logger.warning(
        "Schema drift: column %s removed from %s (model %s) — dimensions/measures invalidated",
        col_name, event.table_name, model_id,
    )


async def _handle_type_changed(
    model_id: object,
    event: SchemaChangeEvent,
    detail: dict,
    db: AsyncSession,
    *,
    previous_types: dict,
    table_ids: set,
) -> None:
    """Record the new type and raise an alert; ``apply_remediation`` rechecks its readers."""
    col_name = detail.get("column_name", "")
    old_type = detail.get("old_data_type", "")
    new_type = detail.get("new_data_type", "")

    # Find the ModelTable (scoped by source — Bug-7886)
    table = await _resolve_model_table(model_id, event, db)
    if table is None:
        return

    # Find the ModelColumn and update its data_type
    col_result = await db.execute(
        select(ModelColumn).where(
            ModelColumn.model_table_id == table.id,
            ModelColumn.column_name == col_name,
        )
    )
    col = col_result.scalar_one_or_none()
    if col is None:
        return

    previous_types.setdefault(col.id, old_type)
    table_ids.add(table.id)
    col.data_type = new_type

    # The alert is an error when a measure's aggregation no longer fits the type.
    meas_result = await db.execute(
        select(Measure).where(
            Measure.model_id == model_id,
            Measure.source_column_id == col.id,
        )
    )
    severity = "error" if any(
        measure_type_drift_reason(meas, col, old_type) for meas in meas_result.scalars().all()
    ) else "warning"

    alert = ModelAlert(
        id=uuid.uuid4(),
        model_id=model_id,  # type: ignore[arg-type]
        severity=severity,
        category="schema_drift",
        title=f"Column type changed: {col_name} ({old_type} → {new_type})",
        detail=(
            f"Column '{col_name}' in '{event.table_name}' changed type from "
            f"'{old_type}' to '{new_type}'."
        ),
        related_object_type="schema_change_event",
        related_object_id=event.id,
    )
    db.add(alert)
    logger.info(
        "Schema drift: type changed %s.%s %s→%s (model %s)",
        event.table_name, col_name, old_type, new_type, model_id,
    )
