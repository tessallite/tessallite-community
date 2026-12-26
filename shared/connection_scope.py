"""Fail-closed project-scope validation for source/target connections.

Bug-5325 / Bug-5326: a ``DataSource`` or ``DataTarget`` row carries a
``project_connection_id``. A legacy or imported row can point that FK at a
``ProjectConnection`` that belongs to a DIFFERENT project (and therefore a
different tenant's source credentials). Create/update guards in the
model-service block NEW cross-project writes, but every READ site that turns a
source/target into a live connection must ALSO refuse such a row rather than
silently execute SQL against another project's database.

This module is the single source of truth for that check. Every execution
site — model-service read endpoints, the query-router introspect endpoint, the
query-router normal-query / aggregate-target / pocket-target execution paths,
and the shared aggregate connection resolver — funnels its connection resolution
through here so the rule (``connection.project_id == owning_model.project_id``)
is enforced in exactly one place and cannot be skipped or diverge per site.

The check is intentionally a plain ``ValueError`` subclass so callers in any
service (with or without FastAPI) can catch it and translate to the right
transport error (HTTP 422, a gateway error frame, a ValueError to the optimizer,
etc.) without this module depending on web frameworks.
"""
from __future__ import annotations

from collections.abc import Collection
from typing import Protocol
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db.models import DataTarget, Model, ProjectConnection
from shared.db.scoped_record import load_scoped_record

# The one text a caller sees. A connection of another project and a connection
# that does not exist read the same, so the answer never confirms that another
# project has a connection.
CONNECTION_NOT_IN_PROJECT = "Connection not found in this project."


class CrossProjectConnectionError(ValueError):
    """Raised when a source/target names a connection that its own project does
    not have: a connection of another project, or one that does not exist. The
    two are not told apart. Fail-closed: the row is misconfigured and must not
    be used to execute against another project's database."""

    def __init__(self, message: str = CONNECTION_NOT_IN_PROJECT) -> None:
        super().__init__(message)


class _HasConnectionRef(Protocol):
    """A DataSource or DataTarget — anything carrying ``project_connection_id``
    and ``model_id``."""

    project_connection_id: UUID
    model_id: UUID


def assert_connection_in_project(
    conn: ProjectConnection,
    expected_project_id: UUID,
) -> None:
    """Fail-closed: raise ``CrossProjectConnectionError`` unless ``conn``
    belongs to ``expected_project_id``.

    ``expected_project_id`` is the project that owns the source/target — i.e.
    the ``project_id`` of the owning ``Model``. This mirrors the create/update
    validators' notion of "the connection belongs to this project".
    """
    if conn.project_id != expected_project_id:
        raise CrossProjectConnectionError()


async def load_connection_in_project(
    db: AsyncSession, connection_id: UUID, project_id: UUID,
) -> ProjectConnection:
    """Load a connection through its project, or raise ``CrossProjectConnectionError``.

    The project is part of the query, so a connection of another project never
    reaches the session.
    """
    conn = await load_scoped_record(db, ProjectConnection, connection_id, project_id=project_id)
    if conn is None:
        raise CrossProjectConnectionError()
    return conn


async def resolve_endpoint_connection(
    db: AsyncSession,
    endpoint: _HasConnectionRef,
    *,
    expected_project_id: UUID,
) -> ProjectConnection:
    """Load and validate the ``ProjectConnection`` for a DataSource/DataTarget.

    Raises ``CrossProjectConnectionError`` when ``expected_project_id`` has no
    such connection.
    """
    return await load_connection_in_project(
        db, endpoint.project_connection_id, expected_project_id
    )


async def resolve_model_target_connections(
    db: AsyncSession,
    *,
    target_ids: Collection[UUID],
    model_id: UUID,
    expected_project_id: UUID,
) -> dict[UUID, ProjectConnection]:
    """Resolve a model's storing connections in one read, omitting out-of-scope targets."""
    if not target_ids:
        return {}
    statement = (
        select(DataTarget.id, ProjectConnection)
        .select_from(DataTarget)
        .join(Model, Model.id == DataTarget.model_id)
        .join(ProjectConnection, ProjectConnection.id == DataTarget.project_connection_id)
        .where(
            DataTarget.id.in_(target_ids),
            DataTarget.model_id == model_id,
            Model.project_id == expected_project_id,
            ProjectConnection.project_id == Model.project_id,
        )
    )
    return {target_id: connection for target_id, connection in (await db.execute(statement)).all()}


async def resolve_endpoint_connection_for_model(
    db: AsyncSession,
    endpoint: _HasConnectionRef,
    *,
    model_id: UUID,
) -> ProjectConnection:
    """Load and validate a DataSource/DataTarget connection against its model.

    Background/job paths (stats collector, schema drift, pocket/aggregate
    materialisation and refresh) frequently have the owning ``model_id`` in
    hand but not the ``Model`` row, and must apply the SAME fail-closed
    cross-project guard the foreground (gateway) paths apply via
    :func:`resolve_endpoint_connection`. This convenience loads the owning
    ``Model`` to read its ``project_id`` and then delegates to
    :func:`resolve_endpoint_connection`, so the rule
    (``connection.project_id == owning_model.project_id``) stays defined in
    exactly one place.

    Raises:

    * ``ValueError`` when the ``Model`` row does not exist.
    * ``CrossProjectConnectionError`` when the model's project has no such
      connection.
    """
    model = await db.get(Model, model_id)
    if model is None:
        raise ValueError(
            f"Model {model_id} not found for connection-scope resolution"
        )
    return await resolve_endpoint_connection(
        db, endpoint, expected_project_id=model.project_id
    )
