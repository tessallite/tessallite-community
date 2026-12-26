"""Resolve source metadata for row-policy previews and authoring."""
from __future__ import annotations

import logging
from uuid import UUID

from sqlalchemy import select
from shared.db.models import DataSource, Dimension, Model, ModelColumn, ModelTable, ProjectConnection, RowSecurityRule
from shared.schemas.connection_type import is_allowed_canonical, normalize_connection_type
from shared.security.predicate_compiler import (
    RowSecurityCompileError, RowSecurityDimensionError, _path_to_column,
    compile_role_predicate,
)

logger = logging.getLogger(__name__)


async def validate_declared_role_predicate(
    db, model_id: UUID, dimension_path: str, expression: str | None,
) -> None:
    """Compile against the protected dimension's discovered column and source."""
    dimension_name = _path_to_column(dimension_path)
    # Check the DSL before resolving types so a wrong dimension retains its
    # specific validation error even when no type exists for that reference.
    compile_role_predicate(expression or "", dimension_path)
    column = (
        await db.execute(
            select(ModelColumn.column_name, ModelColumn.data_type, ProjectConnection.connection_type)
            .select_from(Dimension)
            .join(Model, Model.id == Dimension.model_id)
            .join(ModelColumn, ModelColumn.id == Dimension.source_column_id)
            .join(ModelTable, ModelTable.id == ModelColumn.model_table_id)
            .join(DataSource, DataSource.id == ModelTable.source_id)
            .join(ProjectConnection, ProjectConnection.id == DataSource.project_connection_id)
            .where(
                Dimension.model_id == model_id,
                Dimension.name == dimension_name,
                ModelTable.model_id == model_id,
                ProjectConnection.project_id == Model.project_id,
            )
        )
    ).one_or_none()
    if column is None:
        raise RowSecurityDimensionError(
            f"dimension_path {dimension_path!r} does not resolve to a source column in this model."
        )
    validate_bound_role_predicate(expression, dimension_path, *column)


def validate_bound_role_predicate(
    expression: str | None, dimension_path: str, column_name: str,
    data_type: str | None, connection_type: str | None,
) -> None:
    connector = normalize_connection_type((connection_type or "").lower())
    if not is_allowed_canonical(connector):
        raise RowSecurityCompileError("row-security column source connector is unavailable")
    compile_role_predicate(
        expression or "", dimension_path, connector,
        column_bindings={_path_to_column(dimension_path): (column_name, "", data_type)},
    )


async def _connector_for_source(db, source: DataSource | None) -> str | None:
    """Return the normalized connector string for a resolved source, or None."""
    if source is None:
        return None
    conn = await db.get(ProjectConnection, source.project_connection_id)
    if conn is None:
        return None
    return normalize_connection_type((conn.connection_type or "").lower()) or None


_CONNECTOR_NOTE_AMBIGUOUS = (
    "The protected dimensions in this model span more than one source connector "
    "({connectors}). The preview below was compiled for {chosen} — the model's "
    "primary source — so identifier quoting may differ from the connector that "
    "actually runs the query."
)
_CONNECTOR_NOTE_UNRESOLVED = (
    "The connector for this model's protected dimensions could not be resolved. "
    "The preview below was compiled for {chosen} — the model's primary source — "
    "so identifier quoting may differ from the connector that actually runs the "
    "query."
)
_CONNECTOR_NOTE_DEFAULT = (
    "This model has no reachable source connection, so the preview below was "
    "compiled with the default {chosen} dialect. Identifier quoting may differ "
    "from the connector that actually runs the query."
)

_DEFAULT_CONNECTOR = "postgresql"


async def resolve_model_connector(db, model_id: UUID) -> tuple[str, str | None]:
    """Resolve the connector string for a model's RLS-protected source so the
    simulate preview compiles the predicate with the SAME quoting the runtime
    path uses (F-007-07, Bug-7035).

    Returns ``(connector, note)``. ``note`` is non-None exactly when the
    resolution was NOT definitive — i.e. the protected dimensions were ambiguous
    or unresolvable and a fallback was used (Bug-8904, Bug-7027). The note is
    surfaced to the modeller as ``RowSecuritySimulateResponse.connector_note`` so
    a preview compiled with the wrong quoting is never mistaken for the runtime
    predicate. Previously the fallback was silent at BOTH ends: nothing populated
    the field and nothing rendered it.

    The one fallback that also indicates a broken *deployment* rather than a
    merely ambiguous model — the model has a source but that source's connector
    cannot be resolved at all — is additionally logged, so an operator sees it
    without having to open the preview.

    At query time the router resolves the dialect from the *source the query
    actually touches* (``resolve_target_dialect_for_bound``), i.e. the source
    hosting the column being filtered — NOT an arbitrary first source. The
    simulate preview has no bound query, so it must resolve the equivalent
    source from the row-security configuration itself: the protected
    dimensions the model's enabled rules filter on.

    Resolution (Bug-7035 — was ``DataSource.limit(1)`` unordered, which on a
    multi-source model could pick a source whose dialect differs from the one
    the protected column actually lives on, previewing wrong quoting):

    1. Collect the protected dimension names from every enabled rule's
       ``dimension_path`` (last path segment == dimension/column name).
    2. Map those dimensions -> ``source_column_id`` -> ModelColumn ->
       ModelTable -> DataSource, and collect the distinct connectors.
    3. If the protected dimensions resolve to exactly one connector, use it —
       this is correct regardless of which rule fires for the principal.
    4. If they span multiple connectors (a genuinely ambiguous multi-source
       RLS model), or none resolve, fall back to the model's *earliest* source
       (``created_at`` order — the same primary-source default the runtime
       ``_resolve_target_dialect`` uses), never an arbitrary unordered row.
    5. If the model has no source at all, default to ``"postgresql"`` — the
       compiler's own default — so preview still works for a fresh model.
    """
    # 1. Protected dimension names from enabled rules.
    rule_rows = (
        await db.execute(
            select(RowSecurityRule.dimension_path).where(
                RowSecurityRule.model_id == model_id,
                RowSecurityRule.is_enabled.is_(True),
            )
        )
    ).all()
    protected_names: set[str] = set()
    for row in rule_rows:
        # Real single-column Row unpacks as a 1-tuple; be tolerant of a bare
        # scalar too so the resolver never raises during preview.
        path = row[0] if isinstance(row, (tuple, list)) else getattr(row, "dimension_path", row)
        if path:
            protected_names.add(str(path).rsplit(".", 1)[-1])
    protected_names.discard("")

    # 2. Map protected dimensions -> touched sources -> distinct connectors.
    if protected_names:
        source_rows = (
            await db.execute(
                select(DataSource)
                .join(ModelTable, ModelTable.source_id == DataSource.id)
                .join(ModelColumn, ModelColumn.model_table_id == ModelTable.id)
                .join(Dimension, Dimension.source_column_id == ModelColumn.id)
                .where(
                    Dimension.model_id == model_id,
                    Dimension.name.in_(protected_names),
                )
                .distinct()
            )
        ).scalars().all()
        connectors: set[str] = set()
        for src in source_rows:
            connector = await _connector_for_source(db, src)
            if connector:
                connectors.add(connector)
        # 3. Unambiguous protected-source dialect — use it. This is the ONLY
        #    definitive outcome, so it is the only one that carries no note.
        if len(connectors) == 1:
            return connectors.pop(), None
        ambiguous = sorted(connectors)
    else:
        ambiguous = []

    # A model with no ENABLED rules has no protected dimension to quote, so
    # ``compile_row_security`` returns no predicate at all. Warning about the
    # dialect of a preview that is empty by construction would be pure noise —
    # the note exists to flag a predicate that MIGHT be quoted wrongly, not the
    # absence of one.
    warn = bool(protected_names)

    # 4. Ambiguous / unresolved -> model's earliest (primary) source, matching
    #    the runtime's _resolve_target_dialect fallback (ordered, not arbitrary).
    primary_source = (
        await db.execute(
            select(DataSource)
            .where(DataSource.model_id == model_id)
            .order_by(DataSource.created_at)
            .limit(1)
        )
    ).scalar_one_or_none()
    connector = await _connector_for_source(db, primary_source)

    # 5. No source / no connection -> compiler default.
    if connector is None:
        if primary_source is not None:
            # Bug-7027: the model HAS a source but its dialect could not be
            # resolved (missing connection row, empty connection_type). That is
            # a broken connection, not merely an ambiguous model, so it is
            # logged as well as disclosed — an operator should not have to open
            # the simulate preview to find out. Logged unconditionally of
            # ``warn``: the connection is broken whether or not this particular
            # model happens to have enabled rules.
            logger.warning(
                "_resolve_model_connector: falling back to %s for model %s — "
                "model has a source (DataSource %s) but its connector could "
                "not be resolved",
                _DEFAULT_CONNECTOR,
                model_id,
                # Defensive: the ORM row always carries ``id``, but this is a
                # logging argument evaluated eagerly inside an error path — it
                # must never be the thing that raises.
                getattr(primary_source, "id", None),
            )
        note = _CONNECTOR_NOTE_DEFAULT.format(chosen=_DEFAULT_CONNECTOR)
        return _DEFAULT_CONNECTOR, (note if warn else None)
    if ambiguous:
        # Ambiguity is always worth reporting: it means the model genuinely has
        # protected dimensions on more than one dialect and the preview can only
        # be right for one of them.
        return connector, _CONNECTOR_NOTE_AMBIGUOUS.format(
            connectors=", ".join(ambiguous), chosen=connector
        )
    note = _CONNECTOR_NOTE_UNRESOLVED.format(chosen=connector)
    return connector, (note if warn else None)
