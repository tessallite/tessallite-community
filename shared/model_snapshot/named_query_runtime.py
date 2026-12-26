"""Preserve Named Query runtime state across a definition-only rehydration.

Bug-10202 (FMS-01): discard-draft rewrites the live definition from the latest
saved snapshot without moving the deploy pointer. The rehydrator deletes and
re-inserts every Named Query row, which CASCADE-deletes the refresh-run history
the artifact's ``active_refresh_run_id`` points at. Copying the old pointer back
afterwards referenced a deleted row and failed the transaction.

This module keeps the runtime half coherent as one unit:

* ``capture`` reads, BEFORE the truncate, each live artifact's identity and
  runtime fields, the definition it was serving, and the Named Query's full
  refresh-run history.
* ``restore`` runs AFTER ``_insert_named_queries``. It re-inserts the captured
  run history (same ids) for every Named Query that survives under the same id,
  then restores the artifact runtime fields only where the artifact is
  compatible: the same target and definition, with either the same physical
  identity or a newer table identified by the live publication manifest.
  A compatible artifact also gets its original row id back (Bug-10215): the
  rehydrator re-mints artifact ids, and a refresh worker that was running
  during the discard still finalises (and recovers) by the id it loaded.
  An incompatible artifact keeps the rehydrator's reset (``stale``, no
  manifest, no pointer).

Bug-10255: the saved snapshot may carry no artifact at all, because a Named
Query is saved before its first refresh mints one. The rehydrator then
recreates no artifact row, and the captured one is re-inserted whole (original
id, physical table, runtime) when the definition is unchanged, its target still
belongs to the model, and its run pointer is re-established. When it cannot be
restored its physical table is scheduled for cleanup instead of being leaked.

A Named Query absent from the restored snapshot is a draft-only query (a saved
version always contains every Named Query that still exists live when it was
saved); its physical cleanup is handled by
``_schedule_removed_named_query_cleanup`` and nothing is restored for it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from shared.artifact_location import stored_target_location
from shared.artifact_table_name import new_artifact_table_name
from shared.db.models import (
    DataTarget,
    NamedQuery,
    NamedQueryArtifact,
    NamedQueryRefreshRun,
)
from shared.named_query.star_expansion import is_expandable_star_definition

# Definition fields whose change invalidates a built artifact. Mirrors what
# ``update_named_query`` treats as a definition edit (SQL -> output columns and
# shape) plus the caps, which bound what the build wrote.
_DEFINITION_FIELDS = (
    "definition_sql", "output_columns", "shape", "row_cap", "column_cap",
)
# Artifact identity: the physical generation the runtime state describes. The
# artifact row id is not part of the snapshot and is re-minted on every
# rehydration, so identity is the target plus the physical table it names.
_IDENTITY_FIELDS = ("target_id", "physical_table_name", "target_schema")
# The operational row id a running refresh worker holds (Bug-10215). Not part
# of identity matching (the snapshot never carries it); restored when compatible.
_ROW_ID_FIELD = "id"
# Runtime fields the rehydrator resets on re-insert.
_RUNTIME_FIELDS = (
    "status", "row_manifest", "row_count", "failure_reason",
    "active_refresh_run_id", "last_refresh_at", "retired_at", "proven_as_of_watermark",
    "built_for_version_id", "built_for_epoch", "reuse_version_id", "reuse_epoch", "build_select_sql", "publication_rebuild",
    "built_from_source_tables", "built_from_source_connection_id", "source_update_epoch",
    "source_invalidated_at", "source_update_retry_at", "source_update_build", "source_update_was_servable",
    "source_update_previous_manifest",
)


@dataclass
class _Captured:
    definition: dict[str, Any]
    identity: dict[str, Any] | None
    runtime: dict[str, Any] | None
    artifact_id: UUID | None = None
    # The whole live artifact row, re-inserted when the restored snapshot has
    # no artifact for this query (Bug-10255).
    artifact_row: dict[str, Any] | None = None
    runs: list[dict[str, Any]] = field(default_factory=list)


def _norm(value: Any) -> Any:
    return str(value) if isinstance(value, UUID) else value


def same_named_query_definition(restored: Any, live: dict[str, Any], *, both_deployed: bool = False) -> bool:
    """Two snapshots both record the expanded star, while a draft may omit it."""
    if any(
        _norm(restored[field]) != _norm(live[field])
        for field in _DEFINITION_FIELDS if field != "output_columns"
    ):
        return False
    if not both_deployed and is_expandable_star_definition(str(live.get("definition_sql") or "")):
        # A saved star projection lists the expanded columns.
        return True
    # The snapshot serialiser emits [] for a projection with no recorded
    # output columns. Older live definitions can still hold NULL.
    restored_columns = restored["output_columns"]
    live_columns = live["output_columns"]
    return ([] if restored_columns is None else restored_columns) == (
        [] if live_columns is None else live_columns
    )


async def capture_named_query_runtime(
    model_id: UUID, db: AsyncSession,
) -> dict[UUID, _Captured]:
    """Snapshot live Named Query runtime state for ``model_id``."""
    nq_rows = (
        await db.execute(
            select(NamedQuery.__table__).where(NamedQuery.model_id == model_id)
        )
    ).mappings().all()
    captured: dict[UUID, _Captured] = {
        row["id"]: _Captured(
            definition={f: row[f] for f in _DEFINITION_FIELDS},
            identity=None, runtime=None,
        )
        for row in nq_rows
    }
    if not captured:
        return captured
    ids = list(captured)
    for art in (
        await db.execute(
            select(NamedQueryArtifact.__table__)
            .where(NamedQueryArtifact.named_query_id.in_(ids))
        )
    ).mappings().all():
        entry = captured[art["named_query_id"]]
        entry.identity = {f: art[f] for f in _IDENTITY_FIELDS}
        entry.runtime = {f: art[f] for f in _RUNTIME_FIELDS}
        entry.artifact_id = art[_ROW_ID_FIELD]
        entry.artifact_row = dict(art)
    for run in (
        await db.execute(
            select(NamedQueryRefreshRun.__table__)
            .where(NamedQueryRefreshRun.named_query_id.in_(ids))
        )
    ).mappings().all():
        captured[run["named_query_id"]].runs.append(dict(run))
    return captured


async def _target_belongs_to_model(
    db: AsyncSession, model_id: UUID, target_id: Any,
) -> bool:
    return (
        await db.execute(
            select(DataTarget.id).where(
                DataTarget.id == target_id, DataTarget.model_id == model_id,
            )
        )
    ).first() is not None


def _pointer_restorable(entry: _Captured) -> bool:
    """The artifact's run pointer must name this query's own restored history."""
    active = (entry.runtime or {}).get("active_refresh_run_id")
    return active is None or active in {r["id"] for r in entry.runs}


def _published_location(entry: _Captured) -> bool:
    manifest = (entry.runtime or {}).get("row_manifest")
    active_run_id = (entry.runtime or {}).get("active_refresh_run_id")
    return bool(
        isinstance(manifest, dict) and active_run_id is not None
        and manifest.get("build_refresh_run_id") == str(active_run_id)
        and manifest.get("physical_table_name") == (entry.identity or {}).get("physical_table_name")
    )


async def restore_named_query_runtime(
    model_id: UUID,
    captured: dict[UUID, _Captured],
    db: AsyncSession,
    *,
    requested_by: str | None = None,
    publishing_restore: bool = False,
) -> None:
    """Re-attach captured run history and compatible artifact runtime state."""
    if not captured:
        return
    orphaned: list[dict[str, Any]] = []
    survivors = (
        await db.execute(
            select(NamedQuery.__table__).where(
                NamedQuery.model_id == model_id,
                NamedQuery.id.in_(list(captured)),
            )
        )
    ).mappings().all()
    for nq in survivors:
        entry = captured[nq["id"]]
        if entry.runs:
            await db.execute(insert(NamedQueryRefreshRun), entry.runs)
        if entry.identity is None or entry.runtime is None:
            continue
        definition_compatible = same_named_query_definition(nq, entry.definition)
        art = (
            await db.execute(
                select(NamedQueryArtifact.__table__)
                .where(NamedQueryArtifact.named_query_id == nq["id"])
            )
        ).mappings().first()
        if art is None:
            # Bug-10255: the saved version predates this query's first refresh.
            if (
                entry.artifact_row is not None
                and definition_compatible
                and _pointer_restorable(entry)
                and await _target_belongs_to_model(
                    db, model_id, entry.artifact_row["target_id"],
                )
            ):
                await db.execute(
                    insert(NamedQueryArtifact.__table__), [entry.artifact_row],
                )
            elif entry.artifact_row is not None:
                orphaned.append(entry.artifact_row)
                if (
                    publishing_restore and entry.runtime["retired_at"] is None
                    and (entry.runtime["built_for_version_id"] is not None
                         or entry.runtime["row_manifest"] or entry.runtime["publication_rebuild"])
                ):
                    from shared.named_query.refresh import queue_publication_replacement

                    await queue_publication_replacement(db, model_id, nq["id"])
            continue
        same_target = art["target_id"] == entry.identity["target_id"]
        same_location = all(art[f] == entry.identity[f] for f in _IDENTITY_FIELDS)
        if same_target and not same_location:
            target = await db.get(DataTarget, art["target_id"], populate_existing=True)
            if target is not None:
                same_location = stored_target_location(
                    art["target_schema"], art["physical_table_name"], target.config,
                ) == stored_target_location(
                    entry.identity["target_schema"], entry.identity["physical_table_name"],
                    target.config,
                )
        published_location = _published_location(entry)
        use_live_location = same_target and published_location
        if (
            definition_compatible
            and (same_location or use_live_location)
            and _pointer_restorable(entry)
        ):
            await db.execute(
                update(NamedQueryArtifact)
                .where(NamedQueryArtifact.id == art["id"])
                .values(id=entry.artifact_id, **entry.identity, **entry.runtime)
            )
        elif entry.artifact_row is not None:
            # A snapshot location is not proof of ownership. Detach the reset
            # pointer before scheduling the rejected generation so the refresh
            # lock's current-owner check can distinguish it from a live table.
            if same_location or (publishing_restore and art["physical_table_name"] == entry.identity["physical_table_name"]):
                await db.execute(
                    update(NamedQueryArtifact)
                    .where(NamedQueryArtifact.id == art["id"])
                    .values(physical_table_name=new_artifact_table_name("nq", str(nq["id"])))
                )
            orphaned.append(entry.artifact_row)
    if orphaned:
        # The physical table of an artifact that could not be restored has no
        # row left to reference it: schedule it through the same durable
        # cleanup path a removed Named Query uses (fail-closed when the target
        # no longer resolves).
        from shared.physical_cleanup import REFRESH_SUPERSEDED, schedule_model_physical_cleanup

        await schedule_model_physical_cleanup(
            db,
            model_id=model_id,
            aggregate_definitions=(),
            pocket_definitions=(),
            named_query_artifacts=[NamedQueryArtifact(**row) for row in orphaned],
            requested_by=REFRESH_SUPERSEDED if publishing_restore else (requested_by or "discard-draft"),
        )
