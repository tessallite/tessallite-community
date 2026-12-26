"""Model-service writes of named-set certification across save, delete and restore.

Serving resolution and publication eligibility live in
``shared.named_set_publication``, which the query router uses as well.
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db.models import Model, ModelVersion, NamedSet, NamedSetDeletedCertification, NamedSetVersion
from shared.model_snapshot.import_contracts import (
    REVERT_CERTIFICATION_KEY, NamedSetPublication, named_set_revert_publication,
)
from shared.deploy_resolver_core import index_snapshot_rows, malformed_snapshot_families
from shared.named_set_publication import (
    CERTIFICATION_DEPLOYMENT_KEY,
    PUBLISHED_CERTIFICATION_KEY,
    named_set_certification_history,
    CERTIFICATION_STATUSES,
    CERTIFICATION_VERSION_KEY,
    SNAPSHOT_FAMILY,
    NamedSetSnapshotInvalidError,
    ResolvedNamedSet,
    build_served_named_set,
    definition_snapshot,
    definition_values,
    resolve_served_named_sets,
    snapshot_publications,
)


async def _latest_saved_publications(
    db: AsyncSession, model_id: UUID, candidates: list[NamedSet],
) -> dict[UUID, tuple[NamedSet, NamedSetPublication, UUID]]:
    if not candidates:
        return {}
    data = ModelVersion.snapshot_json
    result = (await db.execute(
        select(
            ModelVersion.id, data[SNAPSHOT_FAMILY],
            data.has_key(REVERT_CERTIFICATION_KEY), data[REVERT_CERTIFICATION_KEY],
        )
        .where(ModelVersion.model_id == model_id, ModelVersion.snapshot_unavailable.is_distinct_from(True))
        .order_by(ModelVersion.version_number.desc())
        .limit(1)
    )).one_or_none()
    if result is None:
        return {}
    version_id, rows, has_baseline, baseline = result
    snapshot = {SNAPSHOT_FAMILY: rows}
    if has_baseline:
        snapshot[REVERT_CERTIFICATION_KEY] = baseline
    if malformed_snapshot_families(snapshot, (SNAPSHOT_FAMILY,)):
        raise NamedSetSnapshotInvalidError("The saved named-set definitions are malformed.")
    indexed = index_snapshot_rows(snapshot, SNAPSHOT_FAMILY)
    pinned = [
        build_served_named_set(indexed[str(row.id)], row)
        for row in candidates if str(row.id) in indexed
    ]
    publications = await snapshot_publications(db, model_id, version_id, snapshot, pinned)
    return {row.id: (row, publications[row.id], version_id) for row in pinned}


async def capture_saved_named_set_publications(
    db: AsyncSession, model_id: UUID, snapshot: dict[str, Any],
) -> None:
    """Pin eligibility in a Save before its model version supersedes the history fence."""
    rows = snapshot.get(SNAPSHOT_FAMILY, [])
    deprecated_ids = [
        UUID(row["id"]) for row in rows if row["certification_status"] == "deprecated"
    ]
    if not deprecated_ids:
        return
    drafts = list(await db.scalars(select(NamedSet).where(
        NamedSet.model_id == model_id, NamedSet.id.in_(deprecated_ids),
    )))
    model = await db.get(Model, model_id)
    deployed, _ = await resolve_served_named_sets(db, model, drafts, allow_draft=True)
    draft_definitions = {row.id: definition_values(row) for row in drafts}
    eligibility = {
        entry.named_set.id: entry.eligible for entry in deployed
        if definition_values(entry.named_set) == draft_definitions[entry.named_set.id]
    }
    saved = await _latest_saved_publications(db, model_id, [
        row for row in drafts if row.id not in eligibility
    ])
    eligibility.update({
        set_id: state.eligible for set_id, (row, state, _) in saved.items()
        if definition_values(row) == draft_definitions[set_id]
    })
    snapshot[REVERT_CERTIFICATION_KEY] = {
        row["id"]: NamedSetPublication.from_status(
            row["certification_status"], previously_eligible=eligibility.get(UUID(row["id"]), False),
        ).snapshot_value()
        for row in rows
    }


@dataclass(frozen=True)
class _CertificationForRestore:
    draft_status: str
    draft_definition: tuple[Any, ...]
    published_status: str | None = None
    published_eligible: bool = False
    published_definition: tuple[Any, ...] | None = None
    published_version_id: str | None = None
    saved_eligible: bool = False
    saved_definition: tuple[Any, ...] | None = None
    history: list[dict[str, Any]] | None = None
    from_deleted: bool = False


async def _capture_live_certification_records(
    db: AsyncSession, model: Model, live_sets: list[NamedSet],
) -> tuple[dict[UUID, ResolvedNamedSet], dict[UUID, tuple[NamedSet, NamedSetPublication, UUID]]]:
    published: dict[UUID, ResolvedNamedSet] = {}
    if live_sets and model.deployed_version_id is not None:
        resolved, _ = await resolve_served_named_sets(db, model, live_sets, allow_draft=True)
        published = {entry.named_set.id: entry for entry in resolved}
    saved = await _latest_saved_publications(db, model.id, [
        row for row in live_sets
        if row.id not in published and row.certification_status == "deprecated"
    ])
    return published, saved


async def record_deleted_named_set_certifications(
    db: AsyncSession, model: Model, deleted_sets: list[NamedSet],
) -> None:
    """Persist authoritative certification and deprecation state before deletion.

    Preserve certification events even when an invalid snapshot prevents
    resolving the current publication. Resolution remains fail-closed.
    """
    for row in deleted_sets:
        try:
            published, saved = await _capture_live_certification_records(db, model, [row])
        except NamedSetSnapshotInvalidError:
            published, saved = {}, {}
        pub = published.get(row.id)
        sav = saved.get(row.id)
        effective_status = (
            "deprecated"
            if row.certification_status == "deprecated"
            or (pub is not None and pub.named_set.certification_status == "deprecated")
            else row.certification_status
        )
        # The FK cascade removes these events. Keep their original positions
        # because undo cutoffs refer to named-set versions, while approval
        # boundaries in the snapshots refer to saved model versions.
        events = await db.scalars(named_set_certification_history(row.id))
        payload: dict[str, Any] = {
            "history": [
                {
                    "version_number": event.version_number,
                    "snapshot": event.snapshot,
                    "changed_by": event.changed_by,
                    "changed_at": event.changed_at.isoformat(),
                    "change_summary": event.change_summary,
                }
                for event in events
            ],
            "draft_status": row.certification_status,
            "draft_row": definition_snapshot(row),
        }
        if pub is not None:
            payload["published"] = {
                "status": pub.named_set.certification_status,
                "eligible": pub.eligible,
                "row": definition_snapshot(pub.named_set),
                "version_id": str(pub.deployed_version_id),
            }
        if sav is not None:
            payload["saved"] = {
                "version_id": str(sav[2]),
                "status": sav[1].status,
                "eligible": sav[1].eligible,
                "row": definition_snapshot(sav[0]),
            }
        stmt = pg_insert(NamedSetDeletedCertification).values(
            model_id=model.id,
            named_set_id=row.id,
            certification_status=effective_status,
            snapshot=payload,
        )
        await db.execute(stmt.on_conflict_do_update(
            index_elements=["model_id", "named_set_id"],
            set_={
                "certification_status": stmt.excluded.certification_status,
                "snapshot": stmt.excluded.snapshot,
                "recorded_at": func.now(),
            },
        ))


async def clear_deleted_named_set_certifications(
    db: AsyncSession, model_id: UUID, named_set_ids: Iterable[UUID],
) -> None:
    """Remove tombstones for named-set identities now restored into the live model."""
    ids = list(named_set_ids)
    if not ids:
        return
    await db.execute(delete(NamedSetDeletedCertification).where(
        NamedSetDeletedCertification.model_id == model_id,
        NamedSetDeletedCertification.named_set_id.in_(ids),
    ))


def _certification_from_deleted_record(
    record: NamedSetDeletedCertification,
) -> _CertificationForRestore:
    data = record.snapshot if isinstance(record.snapshot, dict) else {}
    draft_status = data.get("draft_status")
    if draft_status not in CERTIFICATION_STATUSES:
        draft_status = record.certification_status if record.certification_status in CERTIFICATION_STATUSES else "draft"
    draft_row = data.get("draft_row") if isinstance(data.get("draft_row"), dict) else {}
    pub = data.get("published") if isinstance(data.get("published"), dict) else None
    sav = data.get("saved") if isinstance(data.get("saved"), dict) else None
    if pub is None and sav and sav.get("version_id"):
        pub = sav
    pub_status = pub.get("status") if pub and pub.get("status") in CERTIFICATION_STATUSES else None
    pub_row = pub.get("row") if pub and isinstance(pub.get("row"), dict) else None
    sav_row = sav.get("row") if sav and isinstance(sav.get("row"), dict) else None
    return _CertificationForRestore(
        draft_status=draft_status,
        draft_definition=definition_values(draft_row),
        published_status=pub_status,
        published_eligible=bool(pub.get("eligible")) if pub else False,
        published_definition=definition_values(pub_row) if pub_row is not None else None,
        published_version_id=pub.get("version_id") if pub and isinstance(pub.get("version_id"), str) else None,
        saved_eligible=bool(sav.get("eligible")) if sav else False,
        saved_definition=definition_values(sav_row) if sav_row is not None else None,
        history=data.get("history"),
        from_deleted=True,
    )


async def capture_named_set_certification_for_restore(
    db: AsyncSession,
    model: Model,
    surviving_sets: list[NamedSet],
    *,
    deleted_ids: Iterable[UUID] = (),
) -> dict[UUID, _CertificationForRestore]:
    """Capture the definitions to which current certification applies, including deleted sets."""
    published, saved = await _capture_live_certification_records(db, model, surviving_sets)
    captured: dict[UUID, _CertificationForRestore] = {}
    for row in surviving_sets:
        pub = published.get(row.id)
        sav = saved.get(row.id)
        captured[row.id] = _CertificationForRestore(
            draft_status=row.certification_status,
            draft_definition=definition_values(row),
            published_status=pub.named_set.certification_status if pub is not None else None,
            published_eligible=pub.eligible if pub is not None else False,
            published_definition=definition_values(pub.named_set) if pub is not None else None,
            saved_eligible=sav[1].eligible if sav is not None else False,
            saved_definition=definition_values(sav[0]) if sav is not None else None,
            from_deleted=False,
        )
    missing_ids = [ident for ident in deleted_ids if ident not in captured]
    if missing_ids:
        tombstones = await db.scalars(select(NamedSetDeletedCertification).where(
            NamedSetDeletedCertification.model_id == model.id,
            NamedSetDeletedCertification.named_set_id.in_(missing_ids),
        ))
        for record in tombstones:
            captured[record.named_set_id] = _certification_from_deleted_record(record)
    return captured


def reconcile_restored_named_set_certification(
    restored_sets: list[NamedSet], previous: dict[UUID, _CertificationForRestore],
    snapshot: dict[str, Any],
) -> dict[str, str | dict[str, str | bool]]:
    """Keep approval only for the definition it covered before the restore."""
    target = named_set_revert_publication(snapshot)
    historical = index_snapshot_rows(snapshot, SNAPSHOT_FAMILY) if target is None else {}
    baseline = {}
    for row in restored_sets:
        before = previous.get(row.id)
        set_id = str(row.id)
        target_state = target[set_id] if target is not None else NamedSetPublication.from_status(
            historical.get(set_id, {}).get("certification_status", "draft"),
        )
        was_eligible = target_state.eligible
        if before is not None:
            if before.from_deleted:
                # Re-anchor a recreated row to its authoritative governance state
                # before deletion so withdrawn or deprecated certifications are
                # never resurrected from an older model snapshot.
                row.certification_status = before.draft_status
                was_eligible = False
            definition = definition_values(row)
            has_published = (
                before.published_status is not None and before.published_definition is not None
            )
            matches_publication = has_published and definition == before.published_definition
            if before.draft_status == "deprecated" or before.published_status == "deprecated":
                row.certification_status = "deprecated"
                if has_published:
                    was_eligible = matches_publication and before.published_eligible
                elif before.saved_definition is not None:
                    was_eligible = definition == before.saved_definition and before.saved_eligible
                else:
                    # Without a deployment, carry recorded deprecated
                    # eligibility only for the same draft definition.
                    was_eligible = (
                        target_state.status == "deprecated" and target_state.eligible
                        and definition == before.draft_definition
                    )
            elif matches_publication:
                row.certification_status = before.published_status
            elif definition != before.draft_definition:
                row.certification_status = "draft"
        baseline[set_id] = NamedSetPublication.from_status(
            row.certification_status, previously_eligible=was_eligible,
        ).snapshot_value()
    return baseline


async def restore_named_set_certification_history(
    db: AsyncSession,
    restored_sets: list[NamedSet],
    previous: dict[UUID, _CertificationForRestore],
    *,
    target_version_id: UUID | None,
    actor: str,
) -> None:
    """Restore original decisions before removing their durable deletion records."""
    for row in restored_sets:
        before = previous.get(row.id)
        if before is None or not before.from_deleted:
            continue
        if before.history is not None:
            # An empty history needs no override of any saved baseline. The
            # serving resolver checks each original event against the selected
            # model version and reviewed definition, even after redeployment.
            for event in before.history:
                db.add(NamedSetVersion(
                    named_set_id=row.id,
                    version_number=event["version_number"],
                    snapshot=event["snapshot"],
                    changed_by=event["changed_by"],
                    changed_at=datetime.fromisoformat(event["changed_at"]),
                    change_summary=event["change_summary"],
                ))
            continue

        # Older records retained only the outcome for a single publication.
        # The route selected the target under this model's definition lock.
        # Never turn a live authoring status into a grant on a different version.
        if target_version_id is None or before.published_version_id not in (None, str(target_version_id)):
            continue
        status = before.published_status
        if before.published_eligible:
            if (
                before.published_version_id is None
                or before.published_definition != definition_values(row)
                or status not in ("certified", "shared", "deprecated")
            ):
                continue
            basis = "certified" if status == "deprecated" else status
        else:
            basis = "draft"
            if before.draft_status == "deprecated":
                status = "deprecated"
        statuses = [basis, "deprecated"] if status == "deprecated" else [basis]
        for number, decision in enumerate(statuses, start=1):
            db.add(NamedSetVersion(
                named_set_id=row.id,
                version_number=number,
                snapshot={
                    **definition_snapshot(row),
                    "certification_status": row.certification_status,
                    CERTIFICATION_VERSION_KEY: 0,
                    CERTIFICATION_DEPLOYMENT_KEY: str(target_version_id),
                    PUBLISHED_CERTIFICATION_KEY: decision,
                },
                changed_by=actor,
                change_summary="Restored publication",
            ))
    await db.flush()
