"""Execute a route against its governed source or admitted materialization."""
from __future__ import annotations

from fastapi import HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

import shared.connection_scope as _owner_shared_connection_scope
import src.execution.dispatcher as _owner_execution_dispatcher
import src.routing.aggregate_generation_guard as routing_aggregate_generation_guard
from shared.artifact_target_binding import freeze_target_execution_connection
from shared.db.models import DataSource, DataTarget
from shared.schemas.connection_type import normalize_connection_type
from src.api.source_error_classification import _is_missing_relation_error
from src.ir.logical_query import BoundQuery, RouteDecision
from src.routing.aggregate_generation_guard import (
    assert_aggregate_route_admissible,
    observe_aggregate_generation,
)
from src.routing.artifact_generation_guard import ArtifactGeneration, ServedGeneration
from src.routing.pocket_generation_guard import (
    assert_generation_unchanged,
    assert_pocket_route_admissible,
    observe_pocket_generation,
)


async def _collect_touched_source_ids(
    bound, db: AsyncSession, *, security_column_owners=(), decision: RouteDecision | None = None,
) -> set:
    """Use the routed SQL render's tables for execution source admission."""
    from src.rewrite.dialect_resolution import (
        source_ids_from_rendered_tables, touched_source_ids, verify_routed_source_sql,
    )

    if decision is not None:
        evidence = getattr(bound, "source_evidence", None)
        verify_routed_source_sql(evidence, decision)
        return source_ids_from_rendered_tables(evidence.rendered_source_tables)
    # Non-execution callers that have no routed decision still require a
    # proven render. They do not select the execution endpoint.
    return await touched_source_ids(
        db, bound, security_column_owners=security_column_owners,
        require_rendered_source=True,
    )


CROSS_SOURCE_UNSUPPORTED_ERROR_TYPE = "cross_source_unsupported"
NO_SOURCE_RESOLVABLE_ERROR_TYPE = "no_source_resolvable"


def _query_source_refusal(error_type: str, message: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail={"error_code": error_type.upper(), "detail": message, "error_type": error_type, "message": message},
    )


async def _resolve_query_source(
    model_id: str,
    db: AsyncSession,
    *,
    bound: BoundQuery | None = None,
    touched_source_ids: set | None = None,
    security_column_owners=(),
    decision: RouteDecision | None = None,
) -> DataSource:
    """Return the single ``DataSource`` a query will execute against.

    One of ``bound`` or ``touched_source_ids`` must be supplied. If both
    are provided, ``touched_source_ids`` wins (used by paths that know
    the source directly, e.g. ``/discover/members``).

    Routed execution uses the selected tables of the render that produced its
    SQL, including population joins and security owners. An unproved or empty
    routed table set is refused. For callers without a routing decision, zero
    touched sources use the sole configured source or refuse with
    ``NO_SOURCE_RESOLVABLE`` when there are zero or several.
    Source selection then applies:
        - 1 source touched → returned directly.
        - > 1 source touched → HTTP 400 ``CROSS_SOURCE_UNSUPPORTED``.

    CR-002 Finding 7: the trace builder used to do its own ``.limit(1)``
    lookup against ``DataSource``, which could report a different source
    than the one the executor actually ran against. Both the executor
    and the trace builder now go through this helper so the two views
    are guaranteed consistent.
    """
    from sqlalchemy import select

    if touched_source_ids is None and bound is not None:
        touched_source_ids = await _collect_touched_source_ids(
            bound, db, security_column_owners=security_column_owners, decision=decision,
        )

    if touched_source_ids and len(touched_source_ids) > 1:
        raise _query_source_refusal(
            CROSS_SOURCE_UNSUPPORTED_ERROR_TYPE,
            "This query reads more than one source. Use fields from one source per query.",
        )

    if touched_source_ids and len(touched_source_ids) == 1:
        (chosen_id,) = tuple(touched_source_ids)
        source = await db.get(DataSource, chosen_id)
        if source is None:
            raise _query_source_refusal(
                NO_SOURCE_RESOLVABLE_ERROR_TYPE, "The source selected by this query is no longer configured.",
            )
        return source

    # No field could be traced to a source (a statement naming no field, or
    # fields with no source column). With one configured source that is the
    # source; with several, guessing could read another source's data, so
    # the query is refused (Bug-11345).
    source_rows = await db.execute(
        select(DataSource)
        .where(DataSource.model_id == model_id)
        .order_by(DataSource.created_at)
    )
    sources = source_rows.scalars().all()
    if not sources:
        raise _query_source_refusal(
            NO_SOURCE_RESOLVABLE_ERROR_TYPE, "No source is configured for this model.",
        )
    if len(sources) > 1:
        raise _query_source_refusal(
            NO_SOURCE_RESOLVABLE_ERROR_TYPE,
            "This model reads several sources. Add a field from the table you want to query.",
        )
    return sources[0]


async def _assert_materialization_generation(
    db: AsyncSession, decision: RouteDecision, before: ArtifactGeneration,
) -> ServedGeneration | None:
    """Prove the scanned generation unchanged; return that observation."""
    if decision.route_type == "aggregate":
        observed = await observe_aggregate_generation(db, decision.aggregate_id)
        routing_aggregate_generation_guard.assert_generation_unchanged(
            before, None if observed is None else observed.generation,
            aggregate_id=decision.aggregate_id,
        )
    else:
        observed = await observe_pocket_generation(db, decision.pocket_id)
        assert_generation_unchanged(
            before, None if observed is None else observed.generation,
            pocket_id=decision.pocket_id,
        )
    return observed


async def _scan_materialization(
    bound, decision: RouteDecision, conn, db: AsyncSession, generation: ArtifactGeneration,
) -> tuple[list[dict], int, list[str]]:
    try:
        result = await _owner_execution_dispatcher.execute_on_connection(
            decision.rewritten_query, conn, db, model_id=bound.model.id,
        )
    except Exception as exc:
        if _is_missing_relation_error(exc):
            # Cleanup can drop the superseded table after admission. Report the
            # generation change so all callers, including member discovery,
            # recover through their governed source path.
            await _assert_materialization_generation(db, decision, generation)
        raise
    # The refresh time comes from the statement that proved these rows'
    # generation, so the answer never carries a later build's time.
    decision.served_generation = await _assert_materialization_generation(
        db, decision, generation,
    )
    return result


async def execute_routed_query(
    bound,
    decision: RouteDecision,
    db: AsyncSession,
) -> tuple[list[dict], int, list[str], DataSource | DataTarget]:
    """Execute the rewritten query against the right connection.

    For ``source`` routes, resolves the model's DataSource. For
    ``aggregate`` and ``pocket`` routes, loads the definition's
    DataTarget so the query runs where the materialised table lives
    (Bug-368).

    Returns ``(rows, bytes_processed, columns, execution_endpoint)``
    where ``execution_endpoint`` is either a DataSource or DataTarget —
    the caller passes it to ``_build_trace``.
    """
    if decision.route_type == "aggregate" and decision.aggregate_id:
        from shared.db.models import AggregateDefinition
        agg = await db.get(AggregateDefinition, decision.aggregate_id)
        if agg is None:
            raise ValueError(
                f"AggregateDefinition {decision.aggregate_id} not found — "
                "cannot execute aggregate-routed query"
            )
        target = await db.get(DataTarget, agg.target_id)
        if target is None:
            raise ValueError(
                f"DataTarget {agg.target_id} not found for aggregate "
                f"{decision.aggregate_id}"
            )
        # Bug-5325 fail-closed: reject an aggregate target whose connection
        # belongs to a different project than the model owning the query.
        conn = await _owner_shared_connection_scope.resolve_endpoint_connection(
            db, target, expected_project_id=bound.model.project_id
        )
        conn = freeze_target_execution_connection(conn)
        # Bug-8457 (the aggregate sibling of Bug-8392): an aggregate table is
        # rebuilt in place, so this route names a table, not the GENERATION of
        # it the router proved admissible. Re-prove against live state here,
        # stamp the generation, scan, and re-stamp; a change across the scan
        # discards the rows and falls back to source (handled by the caller).
        # This branch previously had NEITHER half while the pocket branch below
        # had both — the shared-primitive gap CLAUDE.md's discipline exists to
        # catch. See ``routing/artifact_generation_guard``.
        _agg_generation = await assert_aggregate_route_admissible(
            db, bound=bound, decision=decision,
            # The target + connection this scan will actually run on, so the
            # guard can prove the aggregate was BUILT on that same storage.
            # Already resolved above — the check costs no extra query.
            target=target, conn=conn,
        )
        rows, bytes_processed, columns = await _scan_materialization(
            bound, decision, conn, db, _agg_generation,
        )
        return rows, bytes_processed, columns, target

    if decision.route_type == "pocket" and decision.pocket_id:
        from shared.db.models import PocketDefinition
        pocket = await db.get(PocketDefinition, decision.pocket_id)
        if pocket is None:
            raise ValueError(
                f"PocketDefinition {decision.pocket_id} not found — "
                "cannot execute pocket-routed query"
            )
        target = await db.get(DataTarget, pocket.target_id)
        if target is None:
            raise ValueError(
                f"DataTarget {pocket.target_id} not found for pocket "
                f"{decision.pocket_id}"
            )
        # Bug-5325 fail-closed: reject a pocket target whose connection belongs
        # to a different project than the model owning the query.
        conn = await _owner_shared_connection_scope.resolve_endpoint_connection(
            db, target, expected_project_id=bound.model.project_id
        )
        conn = freeze_target_execution_connection(conn)
        # Bug-8392 (TOCTOU): a pocket table is reused in place across refreshes,
        # so the route decision names a table, not the GENERATION of it that the
        # router proved admissible. Re-prove against live state here, stamp the
        # generation, scan, and re-stamp; a change across the scan discards the
        # rows and falls back to source (handled by the caller). See
        # ``routing/pocket_generation_guard`` for why both halves are required.
        _pkt_generation = await assert_pocket_route_admissible(
            db, bound=bound, decision=decision,
            # Bug-8473: the target + connection this scan will actually run on,
            # so the guard can prove the pocket was BUILT on that same storage.
            # Already resolved above — the check costs no extra query.
            target=target, conn=conn,
        )
        rows, bytes_processed, columns = await _scan_materialization(
            bound, decision, conn, db, _pkt_generation,
        )
        return rows, bytes_processed, columns, target

    source = await _resolve_query_source(
        bound.model.id, db, bound=bound, decision=decision,
        security_column_owners=(
            getattr(getattr(decision, "security_compiled", None), "security_column_owners", ()) or ()
        ),
    )
    # Bug-5325 fail-closed: reject a source whose connection belongs to a
    # different project than the model owning the query, before executing
    # any gateway SQL against another project's source database.
    conn = await _owner_shared_connection_scope.resolve_endpoint_connection(
        db, source, expected_project_id=bound.model.project_id
    )
    decision.executed_source_kind = normalize_connection_type(conn.connection_type)
    rows, bytes_processed, columns = await _owner_execution_dispatcher.execute_on_connection(
        decision.rewritten_query, conn, db, model_id=bound.model.id,
    )
    from src.rewrite.period_operations import settle_period_members, unproven_counterpart_note

    note = unproven_counterpart_note(rows, columns)
    rows, columns = settle_period_members(rows, columns)
    if note:
        decision.reason = f"{decision.reason}. {note}" if decision.reason else note
        decision.comparison_unavailable = True
    return rows, bytes_processed, columns, source
