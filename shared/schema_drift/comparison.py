"""Column comparison and dependency classification shared by discovery consumers."""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db.models import (
    Dimension, Join, Measure, Model, ModelColumn, ModelTable, SchemaChangeEvent,
    UserDefinedAttribute, UserDefinedAttributeColumnRef,
)
from shared.type_family import is_numeric

logger = logging.getLogger(__name__)

_NUMERIC_AGG_TYPES = {"sum", "avg", "min", "max", "stddev"}


def measure_type_drift_reason(
    measure: Measure, column: ModelColumn | None, previous_type: str | None = None,
) -> str | None:
    """Return a new or still applicable source type-change invalidation."""
    recorded_reason = getattr(measure, "invalid_reason", None)
    if previous_type is None and not recorded_reason:
        return None
    if column is None or measure.default_agg not in _NUMERIC_AGG_TYPES or is_numeric(column.data_type):
        return None
    prefix = f"Column '{column.column_name}'"
    incompatibility = f"incompatible with aggregation '{measure.default_agg}'."
    changed = f"{prefix} type changed from "
    if previous_type is not None and previous_type.casefold() != column.data_type.casefold():
        return f"{changed}'{previous_type}' to '{column.data_type}', {incompatibility}"
    current = f"{prefix} has source type '{column.data_type}', {incompatibility}"
    if recorded_reason == current or (recorded_reason or "").startswith(changed):
        return recorded_reason
    if previous_type is not None:
        return current
    return None


# A measure reads a physical column through these bindings (the editable model's
# MEASURE_COLUMN_REFERENCES plus its source column); a dimension or hierarchy level through its
# source column; any field through an attribute it names by one of _ATTRIBUTE_BINDINGS.
_MEASURE_BINDINGS = ("source_column_id", "semi_additive_account_column_id",
                     "resolved_date_col_id", "date_dimension_column_id")
_FIELD_BINDINGS = ("source_column_id",)
_JOIN_BINDINGS = ("left_column_id", "right_column_id")
_ATTRIBUTE_BINDINGS = ("user_defined_attribute_id", "date_dimension_uda_id")


def _value(member: object, name: str) -> object:
    return member.get(name) if isinstance(member, dict) else getattr(member, name, None)


def _binding_id(value: object) -> UUID:
    return value if isinstance(value, UUID) else UUID(str(value))


def _columns_read(
    member: object, bindings: tuple[str, ...], attribute_columns: dict[UUID, set[UUID]],
) -> set[UUID]:
    read = {_binding_id(value) for name in bindings if (value := _value(member, name)) is not None}
    for name in _ATTRIBUTE_BINDINGS:
        attribute = _value(member, name)
        if attribute is not None:
            read |= attribute_columns.get(_binding_id(attribute), set())
    return read


def _field_columns(measures, dimensions, levels, attribute_refs, joins) -> set[UUID]:
    """Physical column ids one model version reads structurally: through its measures,
    dimensions and hierarchy levels (directly or through an attribute) and as join keys."""
    attribute_columns: dict[UUID, set[UUID]] = {}
    for attribute_id, column_id in attribute_refs:
        attribute_columns.setdefault(_binding_id(attribute_id), set()).add(_binding_id(column_id))
    read: set[UUID] = set()
    for measure in measures:
        read |= _columns_read(measure, _MEASURE_BINDINGS, attribute_columns)
    for field in [*dimensions, *levels]:
        read |= _columns_read(field, _FIELD_BINDINGS, attribute_columns)
    from shared.semantic.join_predicate import compound_join_references

    for join in joins:
        read |= {_binding_id(value) for name in _JOIN_BINDINGS if (value := _value(join, name)) is not None}
        for operand in compound_join_references(join):
            # A calculated key reads the expanded physical columns its attribute records.
            read |= ({operand.id} if operand.kind == "physical"
                     else attribute_columns.get(operand.id, set()))
    return read


def _deployed_columns(snapshot: dict) -> set[UUID]:
    """The columns the active deployment reads, resolved only through its immutable snapshot."""
    from shared.semantic.hierarchy_resolver import hierarchy_level_dimensions_from_snapshot

    refs = [(ref.get("attribute_id"), ref.get("column_id"))
            for ref in snapshot.get("uda_column_refs", []) or []]
    return _field_columns(snapshot.get("measures", []) or [], snapshot.get("dimensions", []) or [],
                          hierarchy_level_dimensions_from_snapshot(snapshot.get("hierarchies", []) or []),
                          refs, snapshot.get("joins", []) or [])


async def _draft_columns(model_id: object, db: AsyncSession) -> set[UUID]:
    """The columns the editable model reads, resolved only through its own rows."""
    from shared.semantic.hierarchy_resolver import load_hierarchy_level_dimensions

    dimensions = (await db.execute(select(Dimension).where(Dimension.model_id == model_id))).scalars().all()
    measures = (await db.execute(select(Measure).where(Measure.model_id == model_id))).scalars().all()
    joins = (await db.execute(select(Join).where(Join.model_id == model_id))).scalars().all()
    refs = (await db.execute(
        select(UserDefinedAttributeColumnRef.attribute_id, UserDefinedAttributeColumnRef.column_id)
        .join(UserDefinedAttribute, UserDefinedAttribute.id == UserDefinedAttributeColumnRef.attribute_id)
        .where(UserDefinedAttribute.model_id == model_id)
    )).all()
    return _field_columns(measures, dimensions, await load_hierarchy_level_dimensions(model_id, db), refs, joins)


async def critical_columns_by_table(model_id: object, db: AsyncSession) -> dict[object, set[str]]:
    """Physical columns the draft or the active deployment reads, by table: as a field's
    binding or as a join key.  A type change of one is breaking.  Each version resolves through
    its own rows, so draft deletion or rebinding cannot erase a deployed dependency."""
    critical_by_table: dict[object, set[str]] = {}
    draft_ids = await _draft_columns(model_id, db)
    if draft_ids:
        rows = await db.execute(
            select(ModelColumn.model_table_id, ModelColumn.column_name)
            .where(ModelColumn.id.in_(draft_ids))
        )
        for table_id, col_name in rows.fetchall():
            critical_by_table.setdefault(table_id, set()).add(col_name)

    model = await db.get(Model, model_id)
    if model is not None:
        from shared.schema_drift.deployed_dependencies import (
            DeployedSnapshotError, load_published_snapshot,
        )

        try:
            published = await load_published_snapshot(db, model)
        except DeployedSnapshotError as exc:
            # A deployed model whose published bindings cannot be established
            # still gets its physical drift recorded. Treat every registered
            # column as bound so no type change is classed harmless.
            # Classification only: nothing here answers queries from the draft.
            logger.warning(
                "Schema drift on model %s: deployed bindings unavailable (%s); "
                "classifying every column as bound", model_id, exc,
            )
            for table_id, names in (await _all_registered_columns(model_id, db)).items():
                critical_by_table.setdefault(table_id, set()).update(names)
        else:
            if published is not None:
                for table_id, names in published.columns_by_table.items():
                    critical_by_table.setdefault(table_id, set()).update(names)
    return critical_by_table


async def _all_registered_columns(model_id: object, db: AsyncSession) -> dict[object, set[str]]:
    rows = await db.execute(
        select(ModelColumn.model_table_id, ModelColumn.column_name)
        .join(ModelTable, ModelTable.id == ModelColumn.model_table_id)
        .where(ModelTable.model_id == model_id)
    )
    critical: dict[object, set[str]] = {}
    for table_id, col_name in rows.fetchall():
        critical.setdefault(table_id, set()).add(col_name)
    return critical


def is_legacy_precision_metadata(
    old_type: str, new_type: str, source_connector: str | None,
) -> bool:
    """Ignore bounds newly exposed by legacy Snowflake/SQL Server discovery.

    A bare PostgreSQL NUMERIC can be truly unbounded, so its narrowing remains
    an ordinary type change. The other two catalogues always had bounded exact
    types; their old discovery simply omitted the reported precision and scale.
    """
    bases = {
        "snowflake": {"number"},
        "sqlserver": {"numeric", "decimal"},
    }.get((source_connector or "").lower(), set())
    old = old_type.strip().lower()
    if old not in bases:
        return False
    pattern = rf"{re.escape(old)}\s*\(\s*[1-9]\d*\s*,\s*\d+\s*\)"
    return re.fullmatch(pattern, new_type.strip(), re.IGNORECASE) is not None


def diff_schemas(
    table: ModelTable,
    snapshot: dict[str, str],
    actual: dict[str, str],
    critical_names: set[str],
    *,
    source_connector: str | None = None,
) -> list[SchemaChangeEvent]:
    """Compare snapshot vs actual and return SchemaChangeEvent objects."""
    events: list[SchemaChangeEvent] = []
    now = datetime.now(timezone.utc)

    snapshot_cols = set(snapshot.keys())
    actual_cols = set(actual.keys())

    # Added columns (in actual but not in snapshot)
    for col in actual_cols - snapshot_cols:
        events.append(
            SchemaChangeEvent(
                model_id=table.model_id,
                source_id=table.source_id,
                table_name=table.physical_name,
                change_type="column_added",
                is_breaking=False,
                detail={
                    "model_table_id": str(table.id),
                    "column_name": col,
                    "data_type": actual[col],
                },
                detected_at=now,
            )
        )

    # Removed columns (in snapshot but not in actual)
    for col in snapshot_cols - actual_cols:
        events.append(
            SchemaChangeEvent(
                model_id=table.model_id,
                source_id=table.source_id,
                table_name=table.physical_name,
                change_type="column_removed",
                is_breaking=True,  # always breaking
                detail={
                    "model_table_id": str(table.id),
                    "column_name": col,
                    "old_data_type": snapshot[col],
                },
                detected_at=now,
            )
        )

    # Type-changed columns (in both but different type)
    for col in snapshot_cols & actual_cols:
        old_type = snapshot[col]
        new_type = actual[col]
        # A bare numeric is a valid unbounded PostgreSQL type. Its text does
        # not prove that legacy discovery omitted bounds; narrowing must take
        # the normal event/alert/materialisation invalidation path.
        if old_type.lower() != new_type.lower() and not is_legacy_precision_metadata(
            old_type, new_type, source_connector,
        ):
            # Breaking if the column is used as a dimension or measure
            is_breaking = col in critical_names
            events.append(
                SchemaChangeEvent(
                    model_id=table.model_id,
                    source_id=table.source_id,
                    table_name=table.physical_name,
                    change_type="type_changed",
                    is_breaking=is_breaking,
                    detail={
                        "model_table_id": str(table.id),
                        "column_name": col,
                        "old_data_type": old_type,
                        "new_data_type": new_type,
                    },
                    detected_at=now,
                )
            )

    return events


def drift_webhook_payload(model_id: object, events: list[SchemaChangeEvent]) -> dict:
    """The persisted schema-change summary consumed by webhook subscribers."""
    breaking_count = sum(1 for event in events if event.is_breaking)
    return {
        "model_id": str(model_id),
        "event_count": len(events),
        "breaking_count": breaking_count,
        "changes": [
            {
                "table_name": e.table_name,
                "column_name": (e.detail or {}).get("column_name"),
                "change_type": e.change_type,
                "is_breaking": e.is_breaking,
            }
            for e in events
        ],
    }
