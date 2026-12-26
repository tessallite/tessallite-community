"""The deployed snapshot that schema-drift classification may rely on.

Drift classification needs the physical columns the deployment binds.
Aggregate withdrawal uses the same published definition to judge validity
after selecting stored results by build footprint. If the dependency
metadata is unreadable, the reader raises ``DeployedSnapshotError``.
Classification then treats every registered column as bound, and withdrawal
still marks the affected aggregates stale without a validity verdict.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from shared.db.models import Measure, Model, ModelColumn, ModelTable
from shared.deploy_resolver_core import (
    load_deployed_snapshot,
    malformed_snapshot_families,
    snapshot_definition_value,
)
from shared.schema_drift.comparison import (
    _ATTRIBUTE_BINDINGS,
    _FIELD_BINDINGS,
    _JOIN_BINDINGS,
    _MEASURE_BINDINGS,
    _binding_id,
    _deployed_columns,
)

_FAMILIES = (
    "tables", "columns", "measures", "dimensions", "hierarchies",
    "user_defined_attributes", "uda_column_refs", "joins",
)


class DeployedSnapshotError(ValueError):
    """The deployed snapshot cannot establish drift dependencies."""


@dataclass(frozen=True)
class PublishedSnapshot:
    """A validated definition and the physical bindings used for classification."""

    definition: dict[str, Any]
    columns_by_table: dict[UUID, set[str]]


async def load_published_snapshot(db: AsyncSession, model: Model) -> PublishedSnapshot | None:
    """The deployed definition and its resolved physical dependencies.

    Returns ``None`` for an undeployed model. Raises ``DeployedSnapshotError``
    when the snapshot is missing, malformed, or holds a published reference it
    cannot resolve.
    """
    snapshot = await load_deployed_snapshot(
        db, model, family="measures", error_cls=DeployedSnapshotError,
    )
    if snapshot is None:
        return None
    malformed = malformed_snapshot_families(snapshot, _FAMILIES)
    if malformed:
        raise DeployedSnapshotError(f"Malformed deployed families: {', '.join(malformed)}")
    try:
        physical_columns = _physical_columns(snapshot)
        # Aggregate validity also reads each published measure's aggregation.
        for measure in snapshot.get("measures") or []:
            snapshot_definition_value(measure, Measure.__table__.c.default_agg)
        _check_references(snapshot, set(physical_columns))
        columns_by_table: dict[UUID, set[str]] = {}
        for column_id in _deployed_columns(snapshot):
            table_id, name = physical_columns[column_id]
            columns_by_table.setdefault(table_id, set()).add(name)
    except DeployedSnapshotError:
        raise
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise DeployedSnapshotError(f"Unreadable deployed snapshot: {exc}") from exc
    return PublishedSnapshot(snapshot, columns_by_table)


def _physical_columns(snapshot: dict[str, Any]) -> dict[UUID, tuple[UUID, str]]:
    tables = snapshot.get("tables") or []
    table_ids = {
        snapshot_definition_value(row, ModelTable.__table__.c.id) for row in tables
    }
    if len(table_ids) != len(tables):
        raise DeployedSnapshotError("A published table identity is duplicated.")

    fields = ModelColumn.__table__.c
    columns: dict[UUID, tuple[UUID, str]] = {}
    for row in snapshot.get("columns") or []:
        column_id = snapshot_definition_value(row, fields.id)
        table_id = snapshot_definition_value(row, fields.model_table_id)
        name = snapshot_definition_value(row, fields.column_name)
        # Aggregate validity also reads these fields from the published row.
        snapshot_definition_value(row, fields.data_type)
        snapshot_definition_value(row, fields.alias_of_column_id)
        snapshot_definition_value(row, fields.drift_removed)
        if column_id in columns:
            raise DeployedSnapshotError("A published column identity is duplicated.")
        if table_id not in table_ids:
            raise DeployedSnapshotError("A published column's table does not resolve in the snapshot.")
        if not name:
            raise DeployedSnapshotError("A published physical column name is empty.")
        columns[column_id] = (table_id, name)
    return columns


def _check_references(snapshot: dict[str, Any], physical_column_ids: set[UUID]) -> None:
    """Raise when a published field, hierarchy level, attribute column or join
    key reference names a column or attribute the snapshot does not hold: that
    dependency is unknown, never unaffected."""
    held = {
        "physical_column": physical_column_ids,
        "user_defined_attribute": {
            _binding_id(a["id"]) for a in snapshot.get("user_defined_attributes") or []
        },
    }
    # Use the same bindings as the drift column inventory.
    references = [
        (source, row.get(key))
        for family, physical in (("measures", _MEASURE_BINDINGS), ("dimensions", _FIELD_BINDINGS))
        for row in snapshot.get(family) or []
        for source, keys in (("physical_column", physical), ("user_defined_attribute", _ATTRIBUTE_BINDINGS))
        for key in keys
    ]
    references += [
        (level.get("key_attribute_source"), level.get("key_attribute_id"))
        for hierarchy in snapshot.get("hierarchies") or []
        for level in hierarchy.get("levels") or []
    ]
    references += [
        ("physical_column", ref["column_id"]) for ref in snapshot.get("uda_column_refs") or []
    ]
    references += [
        ("physical_column", join.get(key))
        for join in snapshot.get("joins") or []
        for key in _JOIN_BINDINGS
    ]
    from shared.semantic.join_predicate import compound_join_references

    attributes_with_columns = {_binding_id(ref["attribute_id"]) for ref in snapshot.get("uda_column_refs") or []}
    for join in snapshot.get("joins") or []:
        for operand in compound_join_references(join):
            if operand.kind == "physical":
                references.append(("physical_column", operand.id))
                continue
            references.append(("user_defined_attribute", operand.id))
            # A calculated key with no recorded columns has unknown dependencies.
            if operand.id not in attributes_with_columns:
                raise DeployedSnapshotError("A published calculated join key has no recorded source columns.")
    for source, value in references:
        if value is None and source in held:
            continue
        if source not in held or _binding_id(value) not in held[source]:
            raise DeployedSnapshotError(
                f"A published {source or 'unknown'} reference does not resolve in the snapshot."
            )
