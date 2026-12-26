"""Persist the named-set records that a recoverable delete removes."""

from uuid import UUID

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db.models import EntityTranslation, NamedSet, NamedSetDeletion, NamedSetUsage, NamedSetVersion, UserEntityPreference
from shared.deploy_resolver_core import coerce_snapshot_field
from shared.model_snapshot.serialiser import row_to_snapshot_dict
from src.api._scope import purge_entity_soft_references
from src.api.preferences import restore_named_set_preferences
from shared.named_set_publication import named_set_replacement_revision


async def capture_related_records(db: AsyncSession, named_set: NamedSet) -> dict:
    """Capture children after locking the parent against concurrent inserts."""
    set_id, model_id = named_set.id, named_set.model_id
    versions = await db.scalars(select(NamedSetVersion).where(NamedSetVersion.named_set_id == set_id))
    usage = await db.scalars(select(NamedSetUsage).where(NamedSetUsage.named_set_id == set_id))
    links = await db.execute(select(NamedSet.id, NamedSet.replacement_id).where(
        NamedSet.model_id == model_id,
        or_(NamedSet.id == set_id, NamedSet.replacement_id == set_id),
        NamedSet.replacement_id.is_not(None),
    ))
    replacement_links = []
    for source_id, target_id in links:
        replacement_links.append({
            "source_id": str(source_id),
            "target_id": str(target_id),
            "replacement_revision": await named_set_replacement_revision(db, source_id),
        })
    translations, preferences = await purge_entity_soft_references(
        db, model_id=model_id, entity_id=set_id, recoverable=True,
    )
    return {
        # Keep the original token key so existing tokens and certification
        # replay history remain readable. New tokens carry every version.
        "certification_history": [
            row_to_snapshot_dict(row, exclude=("named_set_id",)) for row in versions
        ],
        "usage": [
            row_to_snapshot_dict(row, exclude=("named_set_id",)) for row in usage
        ],
        "translations": [
            row_to_snapshot_dict(row, exclude=("model_id", "entity_id")) for row in translations
        ],
        "preferences": [
            row_to_snapshot_dict(row, exclude=("model_id", "entity_id")) for row in preferences
        ],
        "replacement_links": replacement_links,
    }


def _recovery_rows(cls, records, **scope):
    for record in records:
        values = {key: coerce_snapshot_field(value, cls, key) for key, value in record.items()}
        yield cls(**(values | scope))


async def restore_related_records(db: AsyncSession, named_set: NamedSet, data: dict) -> None:
    """Restore private child records after the parent exists in this transaction."""
    set_scope = {"named_set_id": named_set.id}
    soft_scope = {"model_id": named_set.model_id, "entity_id": named_set.id}
    history = list(data.get("certification_history", []))
    if legacy_event := data.get("certification_change"):
        history.append(legacy_event)
    db.add_all(_recovery_rows(NamedSetVersion, history, **set_scope))
    db.add_all(_recovery_rows(NamedSetUsage, data.get("usage", []), **set_scope))
    db.add_all(_recovery_rows(EntityTranslation, data.get("translations", []), **soft_scope))
    await restore_named_set_preferences(
        db, named_set.model_id,
        list(_recovery_rows(UserEntityPreference, data.get("preferences", []), **soft_scope)),
    )


async def restore_replacement_links(db: AsyncSession, named_set: NamedSet, links: list[dict]) -> None:
    """Restore same-model links once both endpoints exist, under the model lock."""
    for link in links:
        source_id, target_id = UUID(link["source_id"]), UUID(link["target_id"])
        other_id = target_id if source_id == named_set.id else source_id
        other = await db.scalar(select(NamedSet).where(
            NamedSet.id == other_id, NamedSet.model_id == named_set.model_id,
        ))
        source = named_set if source_id == named_set.id else other
        if source is not None and (
            source.replacement_id is not None
            or await named_set_replacement_revision(db, source.id) != link["replacement_revision"]
        ):
            # A later governance action, including a clear, has a different ID.
            # Older numeric revisions cannot prove the original event survived.
            continue
        if other is not None:
            source.replacement_id = target_id
            continue

        # Independent Undo actions can restore the two sets in either order.
        # Hand the edge to the remaining recovery token if it is still usable.
        pending = await db.scalar(select(NamedSetDeletion).where(
            NamedSetDeletion.model_id == named_set.model_id,
            NamedSetDeletion.named_set_id == other_id,
            NamedSetDeletion.expires_at > func.now(),
        ))
        if pending is not None:
            pending_links = pending.snapshot.get("replacement_links", [])
            if link not in pending_links:
                pending.snapshot = {**pending.snapshot, "replacement_links": [*pending_links, link]}
