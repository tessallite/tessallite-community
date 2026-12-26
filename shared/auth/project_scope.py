"""Ownership of project-level request references across services."""
from uuid import UUID

from sqlalchemy import select


def project_scope_column(entity: type):
    """The ``project_id`` column that OWNS this entity, or raise.

    Fails CLOSED. A ``project_id`` attribute alone is not proof of ownership;
    two further conditions are required and both reject real classes in this
    schema:

    * NOT NULL — a nullable ``project_id`` means some rows are owned at the
      tenant level (``UserAccessBinding`` has such rows), so
      ``project_id == :id`` would silently EXCLUDE legitimate rows: the
      deny-everything failure direction, which is just as much a defect as
      accept-everything.
    * a real foreign key to ``projects.id`` — an unconstrained ``project_id``
      is a telemetry correlation field, not an ownership axis.

    Raising here rather than emitting an unrestricted SELECT is the point: an
    unrestricted SELECT is precisely the defect this module exists to prevent,
    and it would look applied while proving nothing.
    """
    name = getattr(entity, "__name__", str(entity))
    column = getattr(entity, "project_id", None)
    if column is None:
        raise TypeError(
            f"{name} has no project_id column, so it cannot be scoped to the "
            "path project. Scope it at the level that actually owns it."
        )
    if getattr(entity, "id", None) is None:
        raise TypeError(
            f"{name} has no id column and cannot be referenced by id from a "
            "request body."
        )
    table_column = entity.__table__.c["project_id"]
    if not any(
        fk.target_fullname == "projects.id" for fk in table_column.foreign_keys
    ):
        raise TypeError(
            f"{name}.project_id is not a foreign key to projects.id, so it is "
            "a loose reference, not an ownership axis."
        )
    if table_column.nullable:
        raise TypeError(
            f"{name}.project_id is nullable, so it is not an ownership axis: "
            "rows with a NULL project_id are owned at another level and would "
            "be silently excluded."
        )
    return column


async def project_reference(db, entity: type, *, project_id: UUID, ref_id: UUID | None):
    """Validate the declaration even for malformed ids, then check both keys."""
    column = project_scope_column(entity)
    if ref_id is None:
        return None
    result = await db.execute(
        select(entity).where(column == project_id, entity.id == ref_id)
    )
    return result.scalars().one_or_none()
