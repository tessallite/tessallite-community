"""Portable ownership for calendar-generated hierarchy captions."""
from collections import defaultdict
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db.models import CalendarHistoryProvenance


def calendar_level_key(level) -> dict:
    """Identity of the generated key; a modeller's replacement is not owned."""
    return {
        "id": str(level.id),
        "key_attribute_id": str(level.key_attribute_id),
        "key_attribute_source": level.key_attribute_source,
        "time_unit": level.time_unit,
    }


async def calendar_history_caption_ids(
    db: AsyncSession, model_id: UUID, *, calendar_id: UUID | None = None,
) -> dict[str, set[str]]:
    statement = select(
        CalendarHistoryProvenance.calendar_id,
        CalendarHistoryProvenance.generated_metadata["generated_level_attribute_ids"],
    ).where(
        CalendarHistoryProvenance.model_id == model_id,
        CalendarHistoryProvenance.calendar_id.is_not(None),
    )
    if calendar_id is not None:
        statement = statement.where(CalendarHistoryProvenance.calendar_id == calendar_id)

    by_calendar: dict[str, set[str]] = defaultdict(set)
    for owner_id, caption_ids in (await db.execute(statement)).all():
        if caption_ids:
            by_calendar[str(owner_id)].update(caption_ids)
    return dict(by_calendar)


def generated_year_caption_ids(date_config: dict, level, attributes, owners) -> set[str]:
    """A caption is generated only while its exact generated Year key survives."""
    if level.time_unit != "year" or calendar_level_key(level) not in (date_config.get("generated_level_keys") or ()):
        return set()
    return {
        str(attribute.id) for attribute in attributes
        if attribute.role == "display"
        and attribute.attribute_source == "physical_column"
        and str(attribute.id) in owners
    }


def portable_caption_ownership(date_config, levels_and_attributes, history_caption_ids):
    """Carry current, proven caption IDs without exporting calendar history."""
    if not isinstance(date_config, dict):
        return date_config
    calendar_id = str(date_config.get("calendar_table_id"))
    owners = set(date_config.get("generated_year_caption_attribute_ids") or ())
    owners.update(history_caption_ids.get(calendar_id, ()))
    if not owners:
        return date_config
    verified = set()
    for level, attributes in levels_and_attributes:
        verified.update(generated_year_caption_ids(date_config, level, attributes, owners))
    return {**date_config, "generated_year_caption_attribute_ids": sorted(verified)}
