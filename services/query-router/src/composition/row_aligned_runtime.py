"""Stage and compose exact-grain row-aligned semantic-program operands.

Pinned shape/evidence checks live in :mod:`row_aligned_contract`.  This module
owns only request-bound workarea staging, PostgreSQL key alignment, and cleanup.
It does not publish receipts or execute a physical child query.
"""
from __future__ import annotations

import logging
import time
import uuid
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, TYPE_CHECKING

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from sqlglot import exp

from shared.connector_qualify import identifier_node, quote_identifier
from shared.semantic.sql_nodes import fragment, number, ordered, render
from shared.config.bootstrap import system_snapshot_get
from shared.db.runtime_workarea_lifecycle import read_database_started_at
from shared.db.runtime import RuntimeDatabaseUnavailable
from shared.db.runtime_workarea import (
    CAPACITY_ID,
    WorkareaCapacity,
    WorkareaCleanupError,
    WorkareaColumn,
    WorkareaLimits,
    WorkareaReservation,
    WorkareaUsage,
    build_operand_relation,
    lookup_reusable_workarea_generation,
    require_free_workarea,
    reservation_from_published_generation,
    reserve_workarea_generation,
    retire_workarea_generation,
    request_operand_share,
    wait_for_workarea,
    workarea_limits,
)

logger = logging.getLogger(__name__)


from shared.saved_result_legality import evaluate_requested_freshness
from shared.workarea_physical_selection import (
    WorkareaPhysicalSelectionError,
    WorkareaRelationGoneError,
    covering_aggregate_blocks_workarea_admission,
    schema_fingerprint_for_columns,
    select_workarea_relation,
)
from shared.db.runtime_workarea_contracts import (
    published_reuse_enabled,
    quoted_relation,
    session_factory_or_default,
    normalize_value,
)
from src.composition.row_aligned_contract import (
    ROW_ALIGNED_VALUE_COLUMN,
    ValidatedRowAlignedOperand,
    ValidatedRowAlignedProgram,
    refuse,
    validate_evidence,
    validate_program,
    uuid_or_refuse,
    secured_fingerprint,
)
from src.composition.semantic_expression import (
    NumericExpressionError,
    compile_numeric_expression,
)
from src.composition.semantic_program import PreparedSemanticProgram
from src.ir.logical_query import ResultTooLargeError, UnsupportedComposedQueryError

if TYPE_CHECKING:
    from src.api.query_contracts import DeferredExecutionEvidence


@dataclass(frozen=True, slots=True)
class RowAlignedRuntimeResult:
    """Unpublished exact-grain composition output and staged state."""

    rows: tuple[dict[str, Any], ...]
    columns: tuple[str, ...]
    output_column: WorkareaColumn
    reservations: tuple[WorkareaReservation, ...]
    reservation_indices: tuple[int, ...]
    usages: Mapping[uuid.UUID, WorkareaUsage]
    usage_by_operand_index: Mapping[int, WorkareaUsage]
    evidence: tuple["DeferredExecutionEvidence | None", ...]
    staging_elapsed_ms: int
    combine_elapsed_ms: int
    truncated: bool = False
    row_limit: int | None = None
    response_controls_applied: bool = False
    #: The validated output columns as the receipt records them, in answer order.
    output_descriptors: tuple[Mapping[str, Any], ...] = ()


def _output_descriptors(
    validated: ValidatedRowAlignedProgram,
    result_stage: Any | None,
) -> tuple[dict[str, Any], ...]:
    """Describe the validated output columns; the receipt records these as they are."""
    descriptors: list[dict[str, Any]] = []
    for column in validated.output_columns:
        source_ref = validated.output_source_refs[column.name.casefold()]
        descriptors.append({
            "name": column.name,
            "data_type": column.sql_type,
            "source": None if source_ref is None else {
                "operand_id": source_ref[0], "measure_id": source_ref[1],
            },
        })
    if result_stage is not None and result_stage.calculation_name:
        descriptors.append(
            {"name": result_stage.calculation_name, "data_type": "NUMERIC", "source": None}
        )
    return tuple(descriptors)


def _validate_output_rows(
    result_rows: Sequence[Mapping[str, Any]],
    *,
    validated: ValidatedRowAlignedProgram,
    result_stage: Any | None = None,
) -> tuple[dict[str, Any], ...]:
    columns = tuple(item.semantic_key for item in validated.output_keys) + tuple(
        item.name for item in validated.output_columns
    )
    typed_columns = validated.output_key_columns + validated.output_columns
    if result_stage is not None and result_stage.calculation_name:
        columns += (result_stage.calculation_name,)
        typed_columns += (WorkareaColumn(result_stage.calculation_name, "NUMERIC"),)
    output: list[dict[str, Any]] = []
    for row_index, row in enumerate(result_rows):
        if not isinstance(row, Mapping) or set(row) != set(columns):
            raise refuse(f"runtime combine row {row_index} has unexpected columns")
        typed: dict[str, Any] = {}
        for name, column in zip(columns, typed_columns, strict=True):
            try:
                typed[name] = normalize_value(row[name], column)
            except (TypeError, ValueError) as exc:
                raise refuse(
                    f"runtime combine column {name!r} has a value incompatible with its pinned type"
                ) from exc
        output.append(typed)
    return tuple(output)


async def _assert_no_duplicate_keys(
    session: AsyncSession,
    reservation: WorkareaReservation,
    key_columns: Sequence[WorkareaColumn],
    *,
    requires_one_row: bool = False,
) -> None:
    keys = [_column(item.name) for item in key_columns]
    query = exp.Select(expressions=[
        *keys, exp.alias_(_count_rows(), identifier_node("__tessallite_duplicate_count")),
    ]).from_(_relation(reservation.relation_name))
    if key_columns:
        query = query.group_by(*keys).having(exp.GT(this=_count_rows(), expression=number(1))).limit(1)
    else:
        # Grand total (zero keys): the operand must hold its one total row.
        comparison = exp.NEQ if requires_one_row else exp.GT
        query = query.having(comparison(this=_count_rows(), expression=number(1)))
    # The workarea is PostgreSQL; this statement keeps PostgreSQL's ``<>``.
    result = await session.execute(text(query.sql(dialect="postgres")))
    if result.first() is not None:
        if requires_one_row:
            raise refuse("each child working table must contain exactly one row")
        raise refuse("a conforming operand contains duplicate alignment key tuples")


def null_safe_key_match(left: str, right: str) -> str:
    """NULL-matching key equality PostgreSQL can hash- or merge-join (Bug-10467).

    ``IS NOT DISTINCT FROM`` is not an equality operator to the planner, so the
    combine could only nested-loop. PostgreSQL array equality compares elements
    with the element type's own ``=`` and treats NULL elements as equal, so
    ``ARRAY[a] = ARRAY[b]`` is true exactly when ``a IS NOT DISTINCT FROM b``
    and is a hashable, mergeable equi-join. The workarea is always PostgreSQL.
    """
    return render(_key_match(fragment(left), fragment(right)))


def _key_match(left: exp.Expression, right: exp.Expression) -> exp.EQ:
    return exp.EQ(this=exp.Array(expressions=[left]), expression=exp.Array(expressions=[right]))


def _column(name: str, table: str | None = None) -> exp.Column:
    """``[table.]"name"``: the workarea's quoted column under an unquoted alias."""
    return exp.Column(
        this=identifier_node(name), table=exp.to_identifier(table) if table else None,
    )


def _relation(relation_name: str, alias: str | None = None) -> exp.Table:
    """The quoted workarea relation, as ``quoted_relation`` writes it."""
    return exp.Table(
        this=fragment(quoted_relation(relation_name)),
        alias=exp.TableAlias(this=exp.to_identifier(alias)) if alias else None,
    )


def _count_rows() -> exp.Count:
    return exp.Count(this=exp.Star())


def _numeric_null() -> exp.Cast:
    return _cast(exp.Null(), "NUMERIC")


def _cast(value: exp.Expression, sql_type: str) -> exp.Cast:
    """``CAST(value AS <sql_type>)`` with the pinned type written as declared."""
    return exp.Cast(
        this=value, to=exp.DataType(this=exp.DataType.Type.USERDEFINED, kind=sql_type),
    )


def _combine_sql(
    *,
    validated: ValidatedRowAlignedProgram,
    reservations_by_index: Mapping[int, WorkareaReservation],
    result_max_rows: int,
    row_limit: int | None = None,
    parent_offset: int = 0,
    parent_limit: int | None = None,
    parent_order_by: Sequence[tuple[str, str]] = (),
    parent_nulls_first: Sequence[bool | None] = (),
    parent_order_coalesce: Sequence[str | None] = (),
    result_stage: Any | None = None,
) -> str:
    key_names = [column.name for column in validated.output_key_columns]
    if not reservations_by_index:
        raise refuse("a row-aligned program has no conforming operand relation")
    # Grand total (Bug-10335): zero keys, so the spine is one row and each
    # operand's single total row joins to it unconditionally.
    spine_parts: list[exp.Select] = (
        [
            exp.Select(expressions=[_column(name) for name in key_names]).from_(
                _relation(reservation.relation_name),
            )
            for _index, reservation in sorted(reservations_by_index.items())
        ]
        if key_names
        else [exp.Select(expressions=[exp.alias_(number(1), "alignment_row")])]
    )
    relation_aliases: dict[int, str] = {}
    joins: list[exp.Join] = []
    spine_alias = "alignment_spine"
    for index, reservation in sorted(reservations_by_index.items()):
        alias = f"operand_{index}"
        relation_aliases[index] = alias
        comparisons = [
            _key_match(_column(name, spine_alias), _column(name, alias)) for name in key_names
        ]
        joins.append(exp.Join(
            this=_relation(reservation.relation_name, alias), side="LEFT",
            on=exp.and_(*comparisons) if comparisons else exp.true(),
        ))

    def value_sql(alias: str) -> str:
        return render(_column(ROW_ALIGNED_VALUE_COLUMN, alias))

    def resolve_reference(operand_id: str, measure_id: str) -> str:
        try:
            key = (
                str(uuid_or_refuse(operand_id, "combine operand id")),
                str(uuid_or_refuse(measure_id, "combine measure id")),
            )
        except UnsupportedComposedQueryError as exc:
            raise NumericExpressionError(str(exc)) from exc
        index = validated.reference_indices.get(key)
        if index is None:
            raise NumericExpressionError("numeric reference has no prepared operand")
        alias = relation_aliases.get(index)
        if alias is None:
            return render(_numeric_null())
        return value_sql(alias)

    try:
        expression = compile_numeric_expression(
            validated.expression,
            resolve_reference=resolve_reference,
        )
        column_expressions = {
            name: compile_numeric_expression(item, resolve_reference=resolve_reference)
            for name, item in validated.column_expressions.items()
        }
    except NumericExpressionError as exc:
        raise refuse(str(exc)) from exc

    order_clause = _order_clause(
        validated, parent_order_by, parent_nulls_first, parent_order_coalesce,
        result_stage=result_stage,
    )

    projection_nodes: list[exp.Expression] = [
        exp.alias_(_column(name, spine_alias), identifier_node(output_key.semantic_key))
        for name, output_key in zip(key_names, validated.output_keys, strict=True)
    ]
    for output_column in validated.output_columns:
        source_index = validated.output_source_indices[output_column.name.casefold()]
        if source_index is None:
            output_value: exp.Expression = fragment(
                column_expressions.get(output_column.name.casefold(), expression)
            )
        else:
            alias = relation_aliases.get(source_index)
            output_value = _column(ROW_ALIGNED_VALUE_COLUMN, alias) if alias is not None else _numeric_null()
        projection_nodes.append(exp.alias_(
            _cast(output_value, output_column.sql_type), identifier_node(output_column.name),
        ))
    spine = spine_parts[0]
    for part in spine_parts[1:]:
        spine = exp.Union(this=spine, expression=part, distinct=True)
    combine_from = exp.Select(expressions=[exp.Star()]).from_(
        exp.Table(this=exp.to_identifier("alignment_spine"), alias=exp.TableAlias(this=exp.to_identifier(spine_alias))),
    )
    combine_from.set("joins", joins)
    return _window_statement(
        ctes=[render(exp.CTE(this=spine, alias=exp.TableAlias(this=exp.to_identifier("alignment_spine"))))],
        projections=[render(item) for item in projection_nodes],
        from_sql=render(combine_from).removeprefix("SELECT * FROM "),
        order_clause=order_clause,
        result_max_rows=result_max_rows,
        row_limit=row_limit,
        parent_offset=parent_offset,
        parent_limit=parent_limit,
        result_stage=result_stage,
        sort_completed_projection=any(value is not None for value in parent_order_coalesce),
    )


def _order_clause(
    validated: ValidatedRowAlignedProgram,
    parent_order_by: Sequence[tuple[str, str]],
    parent_nulls_first: Sequence[bool | None] = (),
    parent_order_coalesce: Sequence[str | None] = (),
    *, result_stage: Any | None = None,
) -> str:
    """ORDER BY over the declared output names only."""
    if parent_nulls_first and len(parent_nulls_first) != len(parent_order_by):
        raise refuse("parent NULL ordering must match the ordering columns")
    if parent_order_coalesce and len(parent_order_coalesce) != len(parent_order_by):
        raise refuse("parent empty-value ordering must match the ordering columns")
    order_sql: list[exp.Ordered] = []
    valid_order_names = {
        item.semantic_key.casefold(): item.semantic_key
        for item in validated.output_keys
    }
    valid_order_names.update(
        {item.name.casefold(): item.name for item in validated.output_columns}
    )
    if result_stage is not None and result_stage.calculation_name:
        valid_order_names[result_stage.calculation_name.casefold()] = result_stage.calculation_name
    for index, (raw_name, raw_direction) in enumerate(parent_order_by):
        if not isinstance(raw_name, str):
            raise refuse("parent ordering references an undeclared output")
        canonical_name = valid_order_names.get(raw_name.strip().casefold())
        if canonical_name is None:
            raise refuse("parent ordering references an undeclared output")
        direction = str(raw_direction).casefold()
        if direction not in {"asc", "desc"}:
            raise refuse("parent ordering direction is unsupported")
        nulls_first = parent_nulls_first[index] if parent_nulls_first else None
        if nulls_first is not None and not isinstance(nulls_first, bool):
            raise refuse("parent NULL ordering is unsupported")
        order_value: exp.Expression = exp.column(identifier_node(canonical_name))
        empty_value = parent_order_coalesce[index] if parent_order_coalesce else None
        if empty_value is not None:
            # Bug-11261: only a finite numeric literal reaches the result sort;
            # never interpolate caller SQL or apply it to individual children.
            try:
                numeric = Decimal(empty_value)
            except (InvalidOperation, TypeError, ValueError) as exc:
                raise refuse("parent empty-value ordering must be numeric") from exc
            if not numeric.is_finite():
                raise refuse("parent empty-value ordering must be finite")
            order_value = exp.Coalesce(this=order_value, expressions=[number(str(numeric))])
        order_sql.append(ordered(order_value, direction, nulls_first))
    return " " + render(exp.Order(expressions=order_sql)) if order_sql else ""


def _window_statement(
    *,
    ctes: Sequence[str],
    projections: Sequence[str],
    from_sql: str,
    order_clause: str,
    result_max_rows: int,
    row_limit: int | None,
    parent_offset: int,
    parent_limit: int | None,
    result_stage: Any | None = None,
    sort_completed_projection: bool = False,
) -> str:
    """The paged, row-capped read of a composite answer — over the combine itself
    or over a stored composite answer table (one copy of the paging rules)."""
    projections = list(projections)
    base_query = render(_select_from(projections, fragment(from_sql)))
    if result_stage is not None:
        import sqlglot
        from src.composition.result_stage import stage_sql

        names = [item.alias_or_name for item in sqlglot.parse_one(base_query, read="postgres").expressions]
        if result_stage.calculation_name:
            names.append(result_stage.calculation_name)
        projections = [quote_identifier("postgresql", name) for name in names]
        from_sql = render(exp.Subquery(
            this=fragment(stage_sql(result_stage, base_query)),
            alias=exp.TableAlias(this=exp.to_identifier("result_values")),
        ))
        base_query = render(_select_from(projections, fragment(from_sql)))
    total_rows_alias = identifier_node("__tessallite_total_rows")
    has_parent_window = bool(parent_offset or parent_limit is not None)
    if has_parent_window:
        # The requested window pages the sorted answer: OFFSET, then LIMIT.
        window = [
            *([exp.Offset(expression=number(parent_offset))] if parent_offset else []),
            *([exp.Limit(expression=number(parent_limit))] if parent_limit is not None else []),
        ]
        probe_limit = result_max_rows + 1
        if row_limit is not None:
            probe_limit = min(row_limit + 1, probe_limit)
        requested_window = " ".join([
            render(_select_from(["*"], exp.to_identifier("composed"))) + order_clause,
            *(render(clause) for clause in window),
        ])
        probed = _select_from(
            [exp.Column(this=exp.Star(), table=exp.to_identifier("requested_window")),
             exp.alias_(exp.Window(this=_count_rows()), total_rows_alias)],
            exp.to_identifier("requested_window"),
        )
        statement = _select_from(["*"], exp.to_identifier("probed"))
        statement.set("with_", exp.With(expressions=[
            *(fragment(cte) for cte in ctes),
            _cte("composed", fragment(base_query)),
            _cte("requested_window", fragment(requested_window)),
            _cte("probed", probed),
        ]))
        # The outer caller cap must see the same order as the SQL window.
        return render(statement) + order_clause + " " + render(exp.Limit(expression=number(probe_limit)))
    if sort_completed_projection:
        # An output alias is a sort key only by itself at its own SELECT
        # level. Expressions such as COALESCE read the completed projection.
        ctes = [*ctes, render(_cte("composed", fragment(base_query)))]
        projections = ["*"]
        from_sql = "composed"
    if row_limit is not None:
        projections.append(render(exp.alias_(exp.Window(this=_count_rows()), total_rows_alias)))
    probe_limit = result_max_rows + 1
    if row_limit is not None:
        # The window count below preserves the hard result cap even when the
        # caller cap is smaller.  Never fetch more than the hard probe.
        probe_limit = min(row_limit + 1, result_max_rows + 1)
    pieces = [render(exp.With(expressions=[fragment(cte) for cte in ctes]))] if ctes else []
    pieces.append(render(_select_from(projections, fragment(from_sql))) + order_clause)
    pieces.append(render(exp.Limit(expression=number(probe_limit))))
    return " ".join(pieces)


def _select_from(projections: Sequence[str | exp.Expression], source: exp.Expression) -> exp.Select:
    return exp.Select(expressions=[fragment(item) for item in projections]).from_(exp.Table(this=source))


def _cte(name: str, body: exp.Expression) -> exp.CTE:
    return exp.CTE(this=body, alias=exp.TableAlias(this=exp.to_identifier(name)))






def _result_max_rows() -> int:
    try:
        value = int(system_snapshot_get("result.max_rows"))
    except (TypeError, ValueError) as exc:
        raise refuse("the result.max_rows setting is invalid") from exc
    if value <= 0:
        raise refuse("the result.max_rows setting must be positive")
    return value


def _caller_row_limit(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise refuse("row_limit must be a positive integer")
    return value


def _parent_row_window(value: Any, *, field: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise refuse(f"{field} must be a non-negative integer")
    return value


async def _cleanup_reservations(
    reservations: Sequence[WorkareaReservation],
    *,
    factory: async_sessionmaker[AsyncSession],
    limits: WorkareaLimits,
) -> None:
    cleanup_error: BaseException | None = None
    for reservation in reversed(reservations):
        if getattr(reservation, "reused", False):
            # Shared published working table — do not drop on this request's failure.
            continue
        try:
            await retire_workarea_generation(
                reservation.generation_id,
                drop_relation=True,
                session_factory=factory,
                limits=limits,
            )
        except BaseException as exc:  # pragma: no cover - defensive cleanup path
            cleanup_error = cleanup_error or exc
    if cleanup_error is not None:
        raise WorkareaCleanupError(
            "row-aligned operand execution failed and reservation cleanup failed"
        ) from cleanup_error



async def _assert_workarea_selectable(
    session,
    reservation: WorkareaReservation,
    columns: Sequence[WorkareaColumn],
) -> None:
    """P4.2: selection-time existence/schema check before combining."""
    verdict = await select_workarea_relation(
        session,
        reservation.relation_name,
        expected_columns=columns,
    )
    if verdict.ok:
        return
    if verdict.planning_miss or any(column.collation is not None for column in columns):
        raise WorkareaPhysicalSelectionError(
            reservation.relation_name,
            status=verdict.status,
            reason=verdict.reason,
        )
    # Probe unavailable: leave to scan-time / combine execution rather than
    # inventing a miss (same posture as aggregate/pocket P4.1 unavailable).


def _is_missing_workarea_relation(exc: BaseException) -> bool:
    """A working table dropped under the combine: PostgreSQL's undefined_table code."""
    from shared.error_sanitizer import _sqlstate_of

    return _sqlstate_of(exc) == "42P01"


#: Bug-10588: the operand's routing reason (and so its receipt step) says why it
#: ran cold when the source it reads could not be captured.
SOURCE_BINDING_UNAVAILABLE_REASON = (
    "working-table reuse skipped: the operand's source binding could not be read"
)


async def capture_operand_source_bindings(db: AsyncSession, operands: Sequence[Any]) -> None:
    """Stamp each conformed operand with the source and data epoch it reads.

    Captured before lookup and before execution: they key the working table, so a
    re-point during the build publishes under the old source and is never reused
    for the new one. A failure leaves both unset, which ``secured_fingerprint``
    treats as "never reuse", and records the typed reason on the operand.
    """
    from shared.artifact_target_binding import current_source_build_binding
    from shared.db.models import Model

    for operand in operands:
        if bool(getattr(operand, "non_conformed", False)):
            continue
        decision = operand.decision
        try:
            async with db.begin_nested():
                binding = await current_source_build_binding(db, operand.model_id)
                epoch = (
                    await db.execute(
                        select(Model.data_epoch).where(Model.id == uuid.UUID(str(operand.model_id)))
                    )
                ).scalar_one_or_none()
            decision.source_binding = binding
            decision.model_data_epoch = epoch
        except Exception:
            logger.warning(
                "composite operand source binding unavailable; reuse disabled",
                exc_info=True,
            )
            decision.source_binding = None
            decision.model_data_epoch = None
            decision.reason = (
                f"{decision.reason}. {SOURCE_BINDING_UNAVAILABLE_REASON}"
                if decision.reason else SOURCE_BINDING_UNAVAILABLE_REASON
            )


async def try_lookup_published_row_aligned_operand(
    *,
    prepared: Any,
    key_columns: Sequence[WorkareaColumn],
    tenant_id: str,
    project_id: Any,
    force_route: str | None = None,
    requested_freshness: Any = None,
    artifact_refreshed_at: datetime | None = None,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    now: datetime | None = None,
) -> Any | None:
    """Select a warm PUBLISHED working table before source execution, or ``None``.

    ``None`` on: reuse disabled; an explicit source request (``Bug-10313``); no secured
    key (user-mapping rule, see ``secured_fingerprint``); no published table inside
    its admission window (the TTL) on the live database incarnation (``Bug-10314``);
    or a table the request's freshness mode does not accept (the shared rule used by
    aggregates, pockets and Named Query results).
    """
    if (not published_reuse_enabled() or force_route == "source"
            or getattr(getattr(prepared, "decision", None), "source_invalidation", None) is not None):
        return None
    secured_fp = secured_fingerprint(prepared, artifact_refreshed_at=artifact_refreshed_at)
    if secured_fp is None:
        return None
    columns = tuple(key_columns) + (
        WorkareaColumn(ROW_ALIGNED_VALUE_COLUMN, "NUMERIC"),
    )
    generation = await lookup_reusable_workarea_generation(
        tenant_id=tenant_id,
        project_id=project_id,
        model_id=getattr(prepared, "model_id", None),
        semantic_fingerprint=secured_fp,
        expected_columns=columns,
        schema_fingerprint=schema_fingerprint_for_columns(columns),
        session_factory=session_factory,
        now=now,
    )
    if generation is None:
        return None
    verdict = evaluate_requested_freshness(
        requested=requested_freshness,
        last_refreshed_at=getattr(generation, "finalized_at", None),
        now=now or datetime.now(timezone.utc),
    )
    return generation if verdict.ok else None


async def assert_workarea_admits_cold_operands(
    cold_operand_count: int,
    conforming_operand_count: int,
    *,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    limits: WorkareaLimits | None = None,
) -> int | None:
    """Bug-10473: refuse BEFORE any cold operand runs on its source when the
    runtime workarea is known not to admit the operand tables staging will
    reserve for them.

    Staging reserves only after every cold operand has executed and buffered its
    rows, so a full workarea used to cost all of that source work and memory
    before refusing. This is an early read of the same ledger with the same
    per-operand share staging reserves. It is not the admission
    authority: ``reserve_workarea_generation`` still decides under its row lock,
    so capacity freed or taken concurrently is judged there as before.

    Bug-10603: returns the in-memory byte limit for reading ONE cold operand
    (``None`` when there are none). A cold result larger than this cannot be
    staged, so its read stops there instead of buffering the whole result. The
    limit is twice the staging share: the in-memory estimate counts small
    values at up to about twice their staged size, and staging stays the
    authority for the exact share.
    """
    if cold_operand_count <= 0:
        return None
    selected_limits = limits or workarea_limits()
    shares = conforming_operand_count
    share_bytes, _share_rows = request_operand_share(selected_limits, shares)
    factory = await session_factory_or_default(session_factory)
    async with factory() as session:
        capacity = await session.get(WorkareaCapacity, CAPACITY_ID)
    if capacity is None:
        raise RuntimeDatabaseUnavailable(
            "runtime workarea capacity metadata is not initialized"
        )
    # Staging builds the operands one after another and each build releases its
    # slot when its table is built, so a request needs one free build slot.
    require_free_workarea(
        capacity, selected_limits,
        byte_count=cold_operand_count * share_bytes, entries=cold_operand_count,
    )
    return 2 * share_bytes


async def stage_and_combine_row_aligned_operands(
    program: PreparedSemanticProgram,
    evidence: Sequence["DeferredExecutionEvidence | None"],
    request_id: Any,
    tenant_id: str,
    project_id: Any,
    *,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    limits: WorkareaLimits | None = None,
    row_limit: int | None = None,
    parent_offset: int | None = None,
    parent_limit: int | None = None,
    parent_order_by: Sequence[tuple[str, str]] = (),
    parent_nulls_first: Sequence[bool | None] = (),
    parent_order_coalesce: Sequence[str | None] = (),
    covering_aggregate_ready: bool = False,
    max_result_rows: int | None = None,
) -> RowAlignedRuntimeResult:
    """Stage conforming children and return an unpublished aligned result."""
    if not isinstance(tenant_id, str) or not tenant_id.strip():
        raise refuse("tenant scope is required")
    request_uuid = uuid_or_refuse(request_id, "request_id")
    project_uuid = uuid_or_refuse(project_id, "project_id")
    if not isinstance(evidence, (tuple, list)):
        raise refuse("deferred evidence must be aligned to prepared operands")
    validated = validate_program(program)
    if any(column.sql_type == "TEXT" and column.collation is None
           for column in validated.output_key_columns):
        raise refuse("a text alignment key has no proven source comparison")
    operands = program.operands
    if len(evidence) != len(operands):
        raise refuse("deferred evidence count must equal prepared operand count")

    validated_operands: list[ValidatedRowAlignedOperand | None] = []
    for index, (prepared, child_evidence) in enumerate(zip(operands, evidence, strict=True)):
        if bool(getattr(prepared, "non_conformed", False)):
            if child_evidence is not None:
                raise refuse("non-conformed operands must not carry physical evidence")
            validated_operands.append(None)
            continue
        validated_operands.append(
            validate_evidence(
                prepared,
                child_evidence,
                prepared_index=index,
                key_columns=validated.output_key_columns,
                tenant_id=tenant_id,
                project_id=project_uuid,
                requires_one_row=validated.requires_one_row,
            )
        )
    conforming = [item for item in validated_operands if item is not None]
    if not conforming:
        raise refuse("a row-aligned program requires at least one conforming operand")
    origins = [item.origin_step_id for item in conforming]
    if len(set(origins)) != len(origins):
        raise refuse("conforming operands must have distinct origin step ids")

    selected_limits = limits or workarea_limits()
    result_max_rows = max_result_rows if max_result_rows is not None else _result_max_rows()
    caller_row_limit = _caller_row_limit(row_limit)
    selected_parent_offset = _parent_row_window(parent_offset, field="parent offset") or 0
    selected_parent_limit = _parent_row_window(parent_limit, field="parent limit")
    has_parent_window = bool(
        selected_parent_offset or selected_parent_limit is not None
    )
    factory = await session_factory_or_default(session_factory)
    reservations: list[WorkareaReservation] = []
    reservation_by_index: dict[int, WorkareaReservation] = {}
    usages: dict[uuid.UUID, WorkareaUsage] = {}
    usage_by_index: dict[int, WorkareaUsage] = {}
    retain_operands = published_reuse_enabled()
    if covering_aggregate_blocks_workarea_admission(
        covering_aggregate_ready=covering_aggregate_ready,
    ):
        raise refuse(
            "a ready covering aggregate stops new working-table admission"
        )
    budget_shares = len(conforming)
    try:
        staging_started = time.monotonic()
        for item in conforming:
            columns = item.key_columns + (
                WorkareaColumn(ROW_ALIGNED_VALUE_COLUMN, "NUMERIC"),
            )
            schema_fp = schema_fingerprint_for_columns(columns)
            reservation = None
            usage = None
            # Reuse is decided once, before source execution; rows fetched from the
            # source in this request are never swapped for an older table (Bug-10313).
            published = getattr(item, "reused_generation", None)
            if published is not None:
                reservation = reservation_from_published_generation(
                    published,
                    request_id=request_uuid,
                    origin_step_id=item.origin_step_id,
                    limits=selected_limits,
                )
                usage = WorkareaUsage(
                    row_count=int(published.row_count or 0),
                    byte_count=int(published.byte_count or 0),
                )
            if reservation is None:
                share_bytes, share_rows = request_operand_share(selected_limits, budget_shares)
                reservation = await wait_for_workarea(lambda: reserve_workarea_generation(
                    tenant_id=tenant_id,
                    project_id=project_uuid,
                    model_id=item.model_id,
                    request_id=request_uuid,
                    origin_step_id=item.origin_step_id,
                    reserved_bytes=share_bytes,
                    row_limit=share_rows,
                    limits=selected_limits,
                    session_factory=factory,
                    semantic_fingerprint=item.semantic_fingerprint if retain_operands else None,
                    schema_fingerprint=schema_fp,
                    comparison_unavailable=bool(getattr(
                        evidence[item.prepared_index].decision, "comparison_unavailable", False,
                    )),
                ))
                # Track before build so failure cleanup retires every reserved gen.
                reservations.append(reservation)
                reservation_by_index[item.prepared_index] = reservation
                usage = await build_operand_relation(
                    reservation,
                    columns,
                    item.rows,
                    session_factory=factory,
                )
            else:
                reservations.append(reservation)
                reservation_by_index[item.prepared_index] = reservation
            if not isinstance(usage, WorkareaUsage):
                raise TypeError("runtime workarea build returned invalid usage")
            usages[reservation.generation_id] = usage
            usage_by_index[item.prepared_index] = usage
        async with factory() as session:
            for item in conforming:
                reservation = reservation_by_index[item.prepared_index]
                columns = item.key_columns + (
                    WorkareaColumn(ROW_ALIGNED_VALUE_COLUMN, "NUMERIC"),
                )
                # Selection-time probe is for choosing an existing published
                # working table. Freshly built operands in this request were
                # just created on this factory; mid-combine gone-error covers
                # drop races after execution starts.
                if getattr(reservation, "reused", False):
                    await _assert_workarea_selectable(
                        session, reservation, columns
                    )
                await _assert_no_duplicate_keys(
                    session,
                    reservation,
                    item.key_columns,
                    requires_one_row=validated.requires_one_row,
                )
        staging_elapsed_ms = max(0, int((time.monotonic() - staging_started) * 1000))

        combine_started = time.monotonic()
        statement = _combine_sql(
            validated=validated,
            reservations_by_index=reservation_by_index,
            result_max_rows=result_max_rows,
            row_limit=caller_row_limit,
            parent_offset=selected_parent_offset,
            parent_limit=selected_parent_limit,
            parent_order_by=parent_order_by,
            result_stage=program.result_stage,
            parent_nulls_first=parent_nulls_first,
            parent_order_coalesce=parent_order_coalesce,
        )
        try:
            async with factory() as session:
                # Bug-10314: every operand must have been built in the database
                # incarnation this connection reads; a restart empties UNLOGGED
                # relations, which would otherwise read as an empty answer.
                live_started_at = await read_database_started_at(session)
                fenced = [
                    (r.relation_name, getattr(r, "database_started_at", None))
                    for r in reservations
                ]
                for relation_name, built_in in fenced:
                    if built_in is not None and built_in != live_started_at:
                        raise WorkareaRelationGoneError(
                            relation_name,
                            detail="the runtime database restarted after this working table was built",
                        )
                result = await session.execute(text(statement))
                result_rows = result.mappings().all()
        except Exception as exc:
            if _is_missing_workarea_relation(exc):
                # Execution already started — bounded database-table error.
                gone = next(
                    (r.relation_name for r in reservations),
                    "unknown",
                )
                raise WorkareaRelationGoneError(gone, detail=str(exc)) from exc
            raise
        visible_rows: Sequence[Mapping[str, Any]] = result_rows
        truncated = False
        if caller_row_limit is not None or has_parent_window:
            total_rows_alias = "__tessallite_total_rows"
            total_rows: int | None = None
            visible_result_rows: list[dict[str, Any]] = []
            for row_index, row in enumerate(result_rows):
                if not isinstance(row, Mapping) or total_rows_alias not in row:
                    raise refuse(
                        "runtime combine row "
                        f"{row_index} has no total-row probe value"
                    )
                candidate_total = row[total_rows_alias]
                if (
                    isinstance(candidate_total, bool)
                    or not isinstance(candidate_total, int)
                    or candidate_total < 0
                ):
                    raise refuse("runtime combine total-row probe has an invalid value")
                if total_rows is not None and candidate_total != total_rows:
                    raise refuse("runtime combine total-row probe is inconsistent")
                total_rows = candidate_total
                visible_result_rows.append(
                    {
                        name: value
                        for name, value in row.items()
                        if name != total_rows_alias
                    }
                )
            total_rows = total_rows or 0
            if caller_row_limit is not None and caller_row_limit <= result_max_rows:
                # The caller asked for the first rows only: return them and say
                # the answer is partial, as the source and complex-SQL paths do.
                truncated = total_rows > caller_row_limit
                visible_rows = visible_result_rows[:caller_row_limit]
            elif total_rows > result_max_rows:
                raise ResultTooLargeError(
                    f"Result exceeds {result_max_rows} rows. "
                    "Add filters or raise the result.max_rows setting."
                )
            else:
                visible_rows = visible_result_rows
        elif len(result_rows) > result_max_rows:
            raise ResultTooLargeError(
                f"Result exceeds {result_max_rows} rows. "
                "Add filters or raise the result.max_rows setting."
            )
        combined_rows = _validate_output_rows(visible_rows, validated=validated, result_stage=program.result_stage)
        if (
            validated.requires_one_row
            and not has_parent_window
            and caller_row_limit is None
            and len(combined_rows) != 1
        ):
            raise refuse("the runtime total must contain exactly one row")
        combine_elapsed_ms = max(0, int((time.monotonic() - combine_started) * 1000))
        output_columns = tuple(item.semantic_key for item in validated.output_keys) + tuple(
            item.name for item in validated.output_columns
        )
        if program.result_stage is not None and program.result_stage.calculation_name:
            output_columns += (program.result_stage.calculation_name,)
        return RowAlignedRuntimeResult(
            rows=combined_rows,
            columns=output_columns,
            output_column=validated.output_column,
            reservations=tuple(reservations),
            reservation_indices=tuple(item.prepared_index for item in conforming),
            usages=dict(usages),
            usage_by_operand_index=dict(usage_by_index),
            evidence=tuple(evidence),
            staging_elapsed_ms=staging_elapsed_ms,
            combine_elapsed_ms=combine_elapsed_ms,
            truncated=truncated,
            row_limit=caller_row_limit,
            response_controls_applied=caller_row_limit is not None or has_parent_window or program.result_stage is not None,
            output_descriptors=_output_descriptors(validated, program.result_stage),
        )
    except BaseException:
        await _cleanup_reservations(
            reservations,
            factory=factory,
            limits=selected_limits,
        )
        raise


__all__ = [
    "ROW_ALIGNED_VALUE_COLUMN",
    "RowAlignedRuntimeResult",
    "stage_and_combine_row_aligned_operands",
    "try_lookup_published_row_aligned_operand",
]
