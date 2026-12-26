"""
Router — combines matching + validation into a single RouteDecision,
then delegates logging.
"""
from __future__ import annotations

import logging
import uuid
from contextlib import nullcontext
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, NamedTuple

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from shared.artifact_version_gate import serving_pair
from shared.schemas.measure_kinds import default_aggregation, is_completed_calculation
from shared.security.restricted_column_closure import restricted_column_ids
from shared.audit.logger import audit
from shared.db.models import (
    DataTarget,
    Persona,
    ProjectConnection,
)
from shared.aggregate_selection import selection_key
from shared.schemas.connection_type import is_allowed_canonical, normalize_connection_type
from shared.aggregate_quantiles import (
    is_quantile_stat_type,
    is_quantile_agg_token,
    quantile_materialization_is_exact,
)
# Bug-8121: imported at module scope ON PURPOSE. The only use is inside the
# audit-failure handler in ``_record_rls_bypass_audit``, whose entire contract
# is that an audit-write failure must NOT block the query. A deferred import
# there would put a second, unguarded failure mode (ImportError, prometheus
# duplicate registration) inside the handler that exists to swallow failures,
# and ``_record_rls_bypass_audit`` is awaited with no try/except around it --
# so a raise would fail the query for exactly the RLS-bypass personas whose
# audit trail just went missing.
from shared.metrics import RLS_BYPASS_AUDIT_FAILURES
from shared.saved_result_legality import evaluate_identity_legality
from src.ir.logical_query import (
    BoundQuery,
    NoAggregateMatchError,
    RouteDecision,
    UnsupportedSQL,
    bound_dimension_names,
    raw_query_statement,
)
from src.routing.aggregate_matcher import (
    AGGREGATE_METADATA_UNAVAILABLE_REASON,
    AggregateMatchResult,
    AggregateSkipReason,
    find_best_aggregate,
    record_aggregate_miss,
    select_stat_pairs,
)
from src.routing.aggregate_generation_guard import aggregate_generation_of
from src.routing.aggregate_population import AggregatePopulationChecker
from src.routing.pocket_matcher import PocketSkipReason, find_best_pocket
from src.routing.pocket_generation_guard import pocket_generation_of
from src.routing.exactness_validator import validate_aggregate_route
from src.routing.whole_period_filters import match_whole_months
from src.rewrite.variant_date import statement_time_comparisons
from src.rewrite.query_rewriter import (
    AggregateRewriteUnsupported,
    rewrite_for_aggregate,
    rewrite_for_pocket,
    rewrite_for_source,
    resolve_target_dialect_for_bound,
    dialect_to_connector,
    dialect_from_connection_type,
)
from src.rewrite.raw_sql import RawRouteUnsupported, rewrite_for_raw
from src.rewrite.pocket import PocketRewriteUnsupported
from src.rewrite.source_graph import SecurityOwnerMultipliesRows
from src.security import (
    CompiledPredicate,
    Principal,
    RowSecurityCompileError,
    compile_row_security,
    has_active_rules,
    render_predicate_for_dialect,
)

if TYPE_CHECKING:
    from sqlglot import exp
    from src.routing.derived_expression_proof import MeasureRequest as DerivedMeasureRequest

logger = logging.getLogger(__name__)

_MULTI_RELATION_WINDOW_UNSUPPORTED = (
    "Window functions across multiple semantic relations are not yet supported "
    "— simplify the query to reference a single model relation"
)
_COMPLEX_MULTI_RELATION_UNSUPPORTED = (
    "Complex SQL over multiple semantic relations is not yet supported "
    "— simplify the query to reference a single model relation"
)


def _uuid_or_none(value) -> uuid.UUID | None:
    if isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError):
        return None


async def _record_rls_bypass_audit(
    db: AsyncSession,
    *,
    bound_query: BoundQuery,
    principal: Principal | None,
    persona: Persona,
    rule_ids: list[str],
    inert: bool = False,
) -> None:
    """Persist a structured platform audit event for a persona carrying
    ``bypass_row_security=true``.

    Two cases:

    * ``inert=False`` (the flag actually skipped active rules): a WARN event
      recording the bypass — WHO bypassed (actor identity), on WHICH model,
      under WHICH persona, and the COUNT/identity of the skipped rules
      (F-008-24). An INFO service log alone is not durable, tenant-scoped, or
      visible in the audit trail.

    * ``inert=True`` (Bug-7046): the persona carries the flag but the model has
      NO active RLS rules for this principal, so the flag does nothing. It is
      still a security-relevant configuration, so record an INFO event with
      ``rules_skipped: []`` and a note that the model carries no active rules.
      This keeps the audit trail self-contained — a security auditor reviewing
      bypass events sees the inert flag without cross-referencing persona config.

    Wrapped so an audit-write failure never blocks the query — the bypass
    decision and its authorization are unchanged.

    Bug-8121: the write is FORCED past the tenant ``audit.log_level`` gate. That
    gate suppresses by returning ``None``, not by raising, so a tenant setting of
    ``off`` (everything) or ``critical`` (which outranks this WARN event, and any
    level above ``info`` for the inert INFO event) silently deleted the only
    durable record of a privileged row-security bypass — without an error and
    without moving the evidence-gap counter below, because gating is not a write
    failure. Whether a security control was skipped is not an operator
    preference; this matches ``audit_required`` (F-022-07) and the Bug-8131
    durable refusal evidence. Persistence failure stays fail-open here: the query
    must not break for the personas whose record just went missing.
    """
    try:
        model = bound_query.model
        logical = bound_query.logical_query
        detail = {
            "persona_id": str(persona.id),
            "persona_name": getattr(persona, "name", ""),
            "rules_skipped": rule_ids,
            "rule_count": len(rule_ids),
            "query_fingerprint": (getattr(logical, "query_fingerprint", "") or "")[:16],
            "protocol": getattr(logical, "protocol", ""),
        }
        if inert:
            # Bug-7046: surface the inert-but-present bypass flag so the audit
            # trail is self-contained.
            detail["inert"] = True
            detail["note"] = (
                "persona carries bypass_row_security=true but the model has no "
                "active row-security rules for this principal; the flag is inert"
            )
        await audit(
            db,
            action="query.rls_bypass",
            severity="info" if inert else "warn",
            actor_email=principal.user_identity if principal is not None else None,
            target_type="model",
            target_id=_uuid_or_none(getattr(model, "id", None)),
            target_name=(
                getattr(model, "display_name", None)
                or getattr(model, "slug", None)
                or str(getattr(model, "id", ""))
            ),
            detail=detail,
            force=True,  # Bug-8121: a tenant level must not delete this evidence
        )
    except Exception:
        logger.warning("Failed to persist RLS-bypass audit event", exc_info=True)
        # Bug-8121: the audit-write failure must not block the query (correct),
        # but the gap must be observable. Increment a monitored failure counter
        # so operators can detect when the durable audit trail is incomplete.
        info = getattr(db, "info", None)
        tenant = str(info.get("tenant_id") or "unknown") if isinstance(info, dict) else "unknown"
        RLS_BYPASS_AUDIT_FAILURES.labels(tenant=tenant).inc()


def _calc_expression_refs(m: object) -> set[str] | None:
    """Parse a calculated measure's expression to its referenced measure names.

    Returns the set of reference names, or ``None`` when the expression is
    absent/blank or cannot be parsed — in either case the caller must fail
    closed. A calculated measure with an empty/whitespace expression is
    malformed (create-time validation forbids it, but a legacy or corrupt
    snapshot row is hydrated directly into an ORM object bypassing that gate);
    we cannot prove it is quantile-free, so it must fire the gate (Codex R3
    finding 3), not silently report "no dependencies".
    """
    expr = getattr(m, "expression", None) or ""
    if not expr.strip():
        return None
    try:
        from shared.semantic.calculated_expression import parse_expression

        parsed = parse_expression(expr)
        return {r.name for r in parsed.references}
    except Exception:
        return None


def _aggregate_metadata_savepoint(db: AsyncSession):
    # Transactional sessions need their transaction restored after a failed
    # optional read. In-memory metadata readers have no transaction to restore.
    return db.begin_nested() if isinstance(db, AsyncSession) else nullcontext()


async def _match_aggregate(
    bound_query: BoundQuery, db: AsyncSession, **options,
) -> tuple[BoundQuery, AggregateMatchResult]:
    """The match and the query it serves: the caller's, or its whole-month equivalent."""
    try:
        async with _aggregate_metadata_savepoint(db):
            result = await find_best_aggregate(bound_query, db, **options)
            if result.aggregate is None:
                equivalent = await match_whole_months(bound_query, db, find_best_aggregate, options)
                if equivalent is not None:
                    return equivalent
            return bound_query, result
    except SQLAlchemyError:
        logger.warning("Aggregate metadata read failed", exc_info=True)
        return bound_query, AggregateMatchResult(skip_reasons=[AggregateSkipReason.METADATA_UNAVAILABLE])


def _connection_dialect(connection: ProjectConnection | None) -> str | None:
    if connection is None:
        return None
    connector = normalize_connection_type((getattr(connection, "connection_type", None) or "").lower())
    if not is_allowed_canonical(connector):
        return None
    return dialect_from_connection_type(connector)


async def _check_aggregate_connection(
    bound_query, aggregate, db, target_dialect, *, security=None,
):
    """Check parity and resolve both render dialects from the same connection rows."""
    from src.routing.cross_connection_parity import (
        UNRESOLVED_SOURCE_REASON,
        artifact_connections,
        parity_refusal,
    )

    try:
        async with _aggregate_metadata_savepoint(db):
            source, target = await artifact_connections(aggregate, db)
            agg_dialect = _connection_dialect(target) or target_dialect
            source_dialect = _connection_dialect(source)
            if source_dialect is None:
                return (
                    agg_dialect, None,
                    UNRESOLVED_SOURCE_REASON,
                    AggregateSkipReason.CONNECTION_BEHAVIOUR_DIFFERS,
                )
            reason = await parity_refusal(
                bound_query, aggregate, db, security=security, connections=(source, target),
            )
            if reason:
                return agg_dialect, source_dialect, reason, AggregateSkipReason.CONNECTION_BEHAVIOUR_DIFFERS
            if await _query_uses_percentile(bound_query, db) and not quantile_materialization_is_exact(
                source_dialect, agg_dialect,
            ):
                return (
                    agg_dialect, source_dialect,
                    "has approximate or unmaterialised quantile columns; "
                    "the source answers the percentile query for exact results",
                    AggregateSkipReason.QUANTILE_PROOF_FAILED,
                )
            return agg_dialect, source_dialect, None, None
    except SQLAlchemyError:
        logger.warning("Aggregate connection proof failed", exc_info=True)
        return target_dialect, None, AGGREGATE_METADATA_UNAVAILABLE_REASON, AggregateSkipReason.METADATA_UNAVAILABLE


async def _query_uses_percentile(bound_query: BoundQuery, db: AsyncSession) -> bool:
    """True if the query requests a quantile through ANY semantic path.

    Bug-7779 (HIGH): the original check inspected only SELECT ``agg_function``,
    so a quantile arriving via a measure ``default_agg`` (a bare ``SELECT
    med_x`` where ``med_x`` has ``default_agg='p50'``), via a HAVING percentile,
    or via a calculated measure (at any nesting depth) whose expanded base stat
    is a quantile skipped the dialect-exactness gate entirely — a BigQuery-
    source aggregate served its ``APPROX_QUANTILES`` column in exact mode. The
    inventory must be SEMANTIC (spec I1): built from resolved measures, HAVING,
    and the COMPLETE expanded dependency DAG, never from surface syntax alone.

    This gate answers one question — "does this query read a quantile value at
    all?" — so that the exactness gate fires. It is deliberately conservative:
    ANY doubt (unparseable expression, missing dependency row, DB failure,
    unparseable HAVING) returns True and the query is held to exact-percentile
    evidence. It never fails open.
    """
    if getattr(bound_query, "quantile_requests", None):
        return True
    lq = bound_query.logical_query

    # (1) Explicit SELECT quantile agg functions (MEDIAN, PERCENTILE_*).
    if any(
        is_quantile_stat_type(getattr(e, "agg_function", None))
        for e in getattr(lq, "select_expressions", []) or []
    ):
        return True

    # (2) HAVING quantile aggregates. Reuse the matcher's HAVING parser so the
    #     inventory and the coverage check agree (Codex R1 finding 2). An
    #     unparseable HAVING yields the ``__unparseable__`` sentinel -> fail
    #     closed by firing the gate. The parser emits the sqlglot function key
    #     for a percentile in HAVING (``median`` / ``percentilecont`` /
    #     ``percentiledisc``), which is NOT a pNN suffix, so recognise those
    #     quantile function keys explicitly in addition to pNN stats.
    having_raw = getattr(lq, "having_raw", None)
    if having_raw:
        from src.routing.aggregate_matcher import _having_aggregate_pairs

        for _meas, _stat in _having_aggregate_pairs(having_raw):
            if _stat == "__unparseable__":
                return True
            if is_quantile_agg_token(_stat):
                return True

    resolved = getattr(bound_query, "resolved_measures", None) or []

    # (3) A resolved measure whose default_agg is a quantile stat (p01..p99, or
    #     the legacy ``median`` token — is_quantile_agg_token catches both). An
    #     explicit query aggregation overrides default_agg (its function was
    #     already checked in (1)/(2)); skip default_agg for such a measure so an
    #     explicit ``SUM(latency)`` over a p50-default measure is not needlessly
    #     held to exact-percentile evidence (Codex R3 finding 2).
    from src.routing.aggregate_matcher import _explicitly_aggregated_measure_names

    _explicit_names = _explicitly_aggregated_measure_names(bound_query)
    if any(
        (getattr(m, "name", None) or "").lower() not in _explicit_names
        and is_quantile_agg_token(default_aggregation(m))
        for m in resolved
    ):
        return True

    # (4) Complete recursive traversal of the calculated-measure dependency DAG.
    #     A precomputed calculated column can match an aggregate by name
    #     (aggregate_matcher.py), so a nested calc whose deep base stat is a
    #     quantile MUST fire the gate even when the intermediate calc is not
    #     itself a quantile. One-level lookup is insufficient — traverse fully
    #     with cycle detection, failing closed on any unresolved/unparseable
    #     dependency (Codex R1 finding 1).
    resolved_by_name = {getattr(m, "name", None): m for m in resolved}
    pending: set[str] = set()
    for m in resolved:
        if not is_completed_calculation(m):
            continue
        refs = _calc_expression_refs(m)
        if refs is None:
            return True  # unparseable calc -> fail closed
        pending |= refs

    if not pending:
        return False

    # Dependency authority is the DEPLOYED SNAPSHOT the binder pins, NOT live
    # draft ORM rows (Codex R2 finding 2). A live draft that lowers a deployed
    # quantile base to ``sum`` must NOT make the gate return False while the
    # aggregate still stores the deployed quantile — that would serve an
    # approximate value in exact mode under version skew. Fall back to live ORM
    # only when no deployed shape is available (undeployed model / missing
    # snapshot), and fail closed if a dependency resolves in neither.
    snapshot_by_name: dict[str, object] = {}
    try:
        from src.semantic.snapshot_resolver import resolve_deployed_shape

        shape = getattr(bound_query, "deployed_shape", None)
        if shape is None:
            shape = await resolve_deployed_shape(bound_query.model, db)
        if shape is not None:
            snapshot_by_name = {
                getattr(mm, "name", None): mm for mm in getattr(shape, "measures", []) or []
            }
    except SQLAlchemyError:
        raise
    except Exception:
        # Cannot resolve the pinned shape -> cannot prove the DAG is
        # quantile-free from the authoritative source; fail closed.
        return True

    from shared.db.models import Measure as _MeasureModel

    seen: set[str] = set()
    while pending:
        name = pending.pop()
        if name in seen:
            continue  # cycle / already-visited guard
        seen.add(name)

        # Prefer the query's resolved measures, then the deployed snapshot; only
        # fall back to a live ORM read when no deployed shape exists at all.
        node = resolved_by_name.get(name) or snapshot_by_name.get(name)
        if node is None:
            if snapshot_by_name:
                # The authoritative deployed shape does not contain this
                # dependency -> cannot prove it quantile-free; fail closed.
                return True
            try:
                result = await db.execute(
                    select(_MeasureModel).where(
                        _MeasureModel.model_id == bound_query.model.id,
                        _MeasureModel.name == name,
                    )
                )
                node = result.scalars().first()
            except SQLAlchemyError:
                raise
            except Exception:
                # Failure resolving a dependency: fail closed.
                return True
            if node is None:
                # Missing dependency row: cannot prove the DAG is quantile-free.
                return True

        if is_quantile_agg_token(default_aggregation(node)):
            return True
        if is_completed_calculation(node):
            refs = _calc_expression_refs(node)
            if refs is None:
                return True  # unparseable nested calc -> fail closed
            pending |= refs - seen

    return False


def _distinct_physical_relation_count(query) -> int:
    """Count distinct physical relations (scans) in the raw SQL.

    Bug-3641: the bare-name ``from_tables`` minus ``cte_aliases`` set difference
    excluded a *physical* scan whose unqualified name collides with a CTE alias
    (e.g. the scan inside ``WITH sales AS (SELECT … FROM sales) SELECT … FROM
    sales, other``), so a genuinely multi-relation complex query slipped past
    the gate. This mirrors ``_inject_security_where``'s scope-aware
    discrimination: a table reference whose scope source is another Scope is a
    CTE / derived-table read; only references resolving to a physical
    ``exp.Table`` count as relations.

    Falls back to the bare-name count when raw SQL is unavailable or cannot be
    scope-analysed — fail loud by *over*-counting (the old behaviour, which
    never under-counted except on the collision case this fix targets), never by
    silently dropping a relation.
    """
    raw_sql = getattr(query, "raw_query", "") or ""
    cte_aliases = {name.lower() for name in getattr(query, "cte_aliases", [])}

    def _bare_name_count() -> int:
        return len({
            name.lower().split(".")[-1]
            for name in getattr(query, "from_tables", [])
            if name.lower().split(".")[-1] not in cte_aliases
        })

    if not raw_sql.strip():
        return _bare_name_count()

    from sqlglot import exp
    from sqlglot.optimizer.scope import Scope, traverse_scope

    try:
        ast = raw_query_statement(query)
        scopes = traverse_scope(ast)
    except Exception:
        return _bare_name_count()

    physical: set[str] = set()
    for scope in scopes:
        for table in scope.tables:
            source = scope.sources.get(table.alias_or_name)
            if isinstance(source, Scope):
                continue  # CTE / derived-table reference, not a physical scan
            if isinstance(source, exp.Table):
                physical.add(source.name.lower().split(".")[-1])
    return len(physical)


def _validate_complex_passthrough(bound_query: BoundQuery) -> None:
    """Reject raw complex SQL whose adapter substitution cannot preserve meaning."""
    query = bound_query.logical_query
    if not getattr(query, "has_complex_sql", False):
        return

    relation_count = _distinct_physical_relation_count(query)
    if relation_count > 1 and not getattr(query, "has_window_functions", False):
        raise UnsupportedSQL(_COMPLEX_MULTI_RELATION_UNSUPPORTED)
    if (
        getattr(query, "has_window_functions", False)
        and relation_count > 1
    ):
        raise UnsupportedSQL(_MULTI_RELATION_WINDOW_UNSUPPORTED)


def _ungrouped_select_dimensions(bound_query: BoundQuery) -> list[str]:
    """Selected dimensions left out of GROUP BY next to a resolved measure.

    Empty for shapes this check does not judge: ``SELECT *``, complex SQL
    (passthrough), a function grain (EXTRACT/DATE_TRUNC/UPPER in GROUP BY
    cannot match bare dimension names) and compound aggregate passthrough.

    A requested name is a measure, not a dimension, when the binder bound it to
    a measure it completed at its aggregation (``bare_measure_inputs`` maps
    each selected spelling to its bound measure: a case variant or an accepted
    source column name differs from the measure's own name). A measure the
    binder kept as a per-row detail value is not in ``resolved_measures`` and
    is judged like any dimension. Ordinary dimensions are compared to the
    grouping grain using their bound names.
    """
    lq = bound_query.logical_query
    measures = getattr(bound_query, "resolved_measures", None) or []
    requested = getattr(lq, "requested_dimensions", None) or []
    if (
        not measures
        or not requested
        or getattr(lq, "select_star", False)
        or getattr(lq, "has_complex_sql", False)
        or getattr(lq, "has_function_grain", False)
        or getattr(bound_query, "has_passthrough_expressions", False)
    ):
        return []
    grouped = set(getattr(lq, "grain", None) or [])
    dimension_names = bound_dimension_names(bound_query)
    measure_names = {m.name for m in measures} | {
        spelling
        for spelling, measure in (getattr(bound_query, "bare_measure_inputs", None) or {}).items()
        if any(measure is resolved for resolved in measures)
    }
    return [
        d for d in requested
        if dimension_names.get(d, d) not in grouped and d not in measure_names
    ]


def _ungrouped_refusal(ungrouped: list[str]) -> Exception:
    """The refusal of a query that selects measures next to ungrouped dimensions (422)."""
    from fastapi import HTTPException

    detail = "; ".join(
        f"Dimension '{d}' appears in SELECT but not in GROUP BY" for d in ungrouped
    )
    return HTTPException(
        status_code=422,
        detail=f"{detail}. When aggregate measures are used, all non-aggregated dimensions must be grouped.",
    )


async def _render_ungrouped_detail(
    bound_query: BoundQuery,
    db: AsyncSession,
    ungrouped: list[str],
    *,
    target_dialect: str | None,
) -> str:
    """Raw rendering of an ungrouped detail-row query, or the ungrouped refusal.

    Such a query is admitted only for the raw route, whose contract renders a
    measure with no per-row value as a typed NULL, as ``SELECT *`` does. The
    ordinary route and the source-only model states render it here, so none
    turns it into a grouped source query; the row-security path renders it
    with its security-owner metadata and refuses it the same way.
    """
    try:
        return await rewrite_for_raw(bound_query, db, target_dialect=target_dialect)
    except RawRouteUnsupported as exc:
        raise _ungrouped_refusal(ungrouped) from exc


def _effective_force_route(bound_query: BoundQuery, requested: str | None = None) -> str | None:
    """Choose detail-row routing from the governed bound SQL surface."""
    if requested is not None:
        return requested
    from sqlglot import exp

    from src.ir.logical_query import raw_query_statements

    try:
        parsed = raw_query_statements(bound_query.logical_query)
        if not parsed or not isinstance(parsed[0], exp.Select):
            return None
        stmt = parsed[0]
        if stmt.find(exp.Group):
            return None

        tables = list(stmt.find_all(exp.Table))
        if not tables:
            return None

        if any(s is not stmt for s in stmt.find_all(exp.Select)):
            return None  # subquery / CTE / derived table anywhere
        if stmt.find(exp.Window):
            return None
        if stmt.args.get("distinct"):
            return None

        agg_types = (exp.Sum, exp.Avg, exp.Count, exp.Min, exp.Max)
        exprs = stmt.expressions
        if not exprs:
            return None

        if isinstance(exprs[0], exp.Star):
            return "raw"

        # A projected column counts as a measure only when the binder bound
        # that spelling to a measure it kept as a measure (identity, not a
        # name shared with some measure).
        resolved_measure_ids = {
            str(measure.id) for measure in bound_query.resolved_measures
            if getattr(measure, "id", None) is not None
        }
        measure_spellings = {
            spelling.casefold()
            for spelling, measure in (getattr(bound_query, "bare_measure_inputs", None) or {}).items()
            if str(getattr(measure, "id", None)) in resolved_measure_ids
        }

        saw_dim_column = False
        saw_aggregate_fn = False
        for col_expr in exprs:
            inner = col_expr.this if isinstance(col_expr, exp.Alias) else col_expr
            if isinstance(inner, agg_types):
                saw_aggregate_fn = True
                continue
            if isinstance(inner, exp.Anonymous):
                fn_name = (inner.this or "").upper()
                if fn_name in ("SUM", "AVG", "COUNT", "MIN", "MAX"):
                    saw_aggregate_fn = True
                    continue
                return None
            if isinstance(inner, exp.Column):
                if inner.name.casefold() not in measure_spellings:
                    saw_dim_column = True
                continue
            return None  # CASE, COALESCE, arithmetic, literals, casts, ...

        if saw_aggregate_fn:
            return None
        if saw_dim_column:
            return "raw"
        return None  # only flat measure columns
    except Exception:
        return None


async def route_query(
    bound_query: BoundQuery,
    db: AsyncSession,
    principal: Principal | None = None,
    force_route: str | None = None,
    persona: Persona | None = None,
    row_security: CompiledPredicate | None = None,
    render_dialect: str | None = None,
) -> RouteDecision:
    """Retain source measure grain after the ordinary security/routing gates.

    ``render_dialect`` (Bug-10330, owner-approved): render the SQL in this dialect
    instead of the source's. Aggregate builds ask for canonical PostgreSQL and
    translate it once with sqlglot when they send it to a database; nothing else
    in the routing decision changes.
    """
    from src.rewrite.fact_grain_sql import (
        preserve_bound_measure_row_grain, selected_group_requires_exact_grain,
    )

    multiple_facts = selected_group_requires_exact_grain(bound_query)
    decision = await _route_query(
        bound_query, db, principal, force_route, persona, row_security,
        render_dialect=render_dialect,
    )
    source_epoch = getattr(bound_query.model, "source_update_epoch", 0)
    if (decision.route_type in {"source", "raw"} and isinstance(source_epoch, int)
            and source_epoch and _effective_force_route(bound_query, force_route) != "source"):
        await _report_source_update_fallback(
            decision, bound_query, db, principal, force_route, persona, row_security, render_dialect,
        )
    if multiple_facts and decision.route_type == "source":
        decision.rewritten_query = await preserve_bound_measure_row_grain(bound_query, db, decision)
    return decision


async def _report_source_update_fallback(
    decision: RouteDecision,
    bound_query: BoundQuery,
    db: AsyncSession,
    principal: Principal | None,
    force_route: str | None,
    persona: Persona | None,
    row_security: CompiledPredicate | None,
    render_dialect: str | None,
) -> None:
    """Identify the saved result the same governed route would have used."""
    from shared.source_updates import has_source_update_candidates, read_source_invalidation

    try:
        async with db.begin_nested():
            if not await has_source_update_candidates(db, bound_query.model.id):
                return
            candidate = await _route_query(
                bound_query, db, principal, force_route, persona, row_security,
                render_dialect=render_dialect,
                source_update_probe=True,
            )
            if isinstance(candidate, RouteDecision):
                decision.source_invalidation = await read_source_invalidation(
                    db, bound_query.model.id, candidate.route_type,
                    candidate.aggregate_id or candidate.pocket_id,
                )
    except (SQLAlchemyError, ValueError):
        logger.warning("Could not prove source update freshness for model %s", bound_query.model.id, exc_info=True)
    if decision.source_invalidation is not None:
        decision.reason = f"{decision.reason}. Stored result invalidated by a source update"


class _StructuralSourceGate(NamedTuple):
    """Model or query state that rules out every accelerated route."""

    why: str
    reason: str
    skip_code: str


def _structural_source_gate(bound_query: BoundQuery) -> _StructuralSourceGate | None:
    """The one verdict both routing branches apply before any matcher runs.

    With and without row security the same state gives the same route reason,
    the same forced-route refusal and, for invalid objects, the same Model
    Health alert.
    """
    if str(getattr(bound_query.model, "status", "") or "").lower() == "disabled":
        return _StructuralSourceGate(
            "the model is disabled",
            "Model is disabled; aggregate routing bypassed",
            AggregateSkipReason.MODEL_DISABLED,
        )
    if not bool(getattr(bound_query.model, "aggregations_enabled", True)):
        return _StructuralSourceGate(
            "aggregations are disabled for this model",
            "Aggregations are disabled for this model",
            AggregateSkipReason.AGGREGATIONS_DISABLED,
        )
    invalid = getattr(bound_query, "uses_invalid_objects", None)
    if invalid:
        names = ", ".join(f"{kind}:{name}" for kind, name in invalid)
        return _StructuralSourceGate(
            "it references invalid semantic objects",
            f"Query references invalid semantic objects — routed to source ({names})",
            AggregateSkipReason.INVALID_SEMANTIC_OBJECTS,
        )
    return None


def _reject_incompatible_force(force_route: str | None, why: str) -> None:
    """F-004-08: a structural source-only reason cannot honour a forced fast
    path; raise rather than silently returning source."""
    if force_route in ("aggregate", "pocket"):
        raise NoAggregateMatchError(
            f"force_route={force_route!r} is incompatible with this query: "
            f"{why}. Remove force_route to run the query against the source."
        )


def _miss_skip_reasons(
    skip_reasons: list[str] | None, late_skip_reason: str | None,
) -> list[str]:
    """The matcher's skip codes plus the late refusal of its chosen candidate.

    The miss logger and the optimizer read these codes (constitution 4.19), so a
    route that ran the matcher and served no aggregate always records at least
    one: ``no_aggregate`` when the matcher found no candidate at all.
    """
    if late_skip_reason == AggregateSkipReason.METADATA_UNAVAILABLE:
        # Incomplete admission offers no evidence that a new table will help.
        return [late_skip_reason]
    codes = list(skip_reasons or [])
    if late_skip_reason is not None:
        codes.append(late_skip_reason)
    return codes or [AggregateSkipReason.NO_AGGREGATE]


async def _route_query(
    bound_query: BoundQuery,
    db: AsyncSession,
    principal: Principal | None = None,
    force_route: str | None = None,
    persona: Persona | None = None,
    row_security: CompiledPredicate | None = None,
    *,
    render_dialect: str | None = None,
    source_update_probe: bool = False,
) -> RouteDecision:
    """
    1. Find the best aggregate candidate.
    2. Validate the candidate against exactness rules.
    3. Rewrite the query for the chosen path.
    4. Return a RouteDecision (logging is handled by the caller).

    If the bound query references any semantic objects currently
    marked ``is_invalid=True`` (see Phase 1 of the model-health plan),
    skip the aggregate matcher and go straight to the source path so
    the end user gets a usable result whenever structurally possible,
    and record a ``query_fallback`` alert so the modeler sees the
    query attempt in the Model Health tab.

    ``force_route="source"`` (Phase 5.2) bypasses aggregate and pocket
    matching and rewrites against the source directly. The row-security
    predicate is still injected into every scan of that source query — a
    force-live override cannot expand the caller's row set.

    ``persona`` (Phase 8.C.1) — when supplied and its
    ``bypass_row_security`` flag is true, the router skips row-security
    entirely for that execution: no rule is compiled and no predicate is
    injected, so aggregate + pocket matching runs unconditionally rather
    than only for candidates that can prove they carry the predicate
    (Bug-8397 — an active rule does NOT disable the fast paths; see
    ``_route_with_row_security`` below and ``_aggregate_is_rls_safe`` /
    ``_pocket_is_rls_safe`` for the per-artifact proof each must pass). The
    bypass is structured-logged AND persisted as a platform audit event
    (F-008-24) so operators can review it in the audit trail.

    ``row_security`` (Bug-7038) — when supplied, the caller has already
    compiled the RLS rules for this principal (e.g. to include the policy
    hash in the cache key). The router uses this result instead of
    recompiling. When ``None`` and a principal is present, the router
    compiles row-security itself (backwards-compatible with all existing
    call sites).
    """
    from src.rewrite.fact_grain_sql import selected_group_requires_exact_grain

    force_route = _effective_force_route(bound_query, force_route)
    _validate_complex_passthrough(bound_query)
    await _ensure_valid_user_defined_attributes(bound_query, db)

    # The raw renderer emits detail rows. A linked fact group needs its
    # population-preserving source renderer even when a client requests raw.
    _raw_route_flag = force_route == "raw" and not selected_group_requires_exact_grain(bound_query)

    # One SELECT-vs-GROUP-BY rule for every caller, with or without row
    # security and whatever route is pinned: admissibility is decided here,
    # before the row-security branch. Only an ungrouped detail-row query the
    # raw route may render goes on; every branch below that serves it renders
    # it through ``_render_ungrouped_detail``, which refuses it the same way
    # when the raw builder cannot represent it. Route selection, the
    # structural model-state branches and their diagnostics keep their order.
    _ungrouped = _ungrouped_select_dimensions(bound_query)
    if _ungrouped and not (
        _raw_route_flag
        and not getattr(bound_query.logical_query, "has_unresolvable_where", False)
    ):
        raise _ungrouped_refusal(_ungrouped)

    # Column security is not decided here: the query was bound over the
    # persona's scoped model (persona_gate.bind_query_with_persona_surface),
    # so a withheld column already failed at binding (constitution 1.3a).

    # Bug-899: Use touched-source dialect so the rewrite dialect matches the
    # execution dialect. resolve_target_dialect_for_bound walks the bound
    # query's column mappings to find the DataSource the query will actually
    # hit, instead of picking an arbitrary first source for the model.
    _target_dialect_early = render_dialect or await resolve_target_dialect_for_bound(db, bound_query)
    _connector = dialect_to_connector(_target_dialect_early)

    # Phase 5.1 — row security. If any rule applies to the principal,
    # route through the RLS-aware path. Bug-7038: callers that pre-compile
    # row_security for cache keying pass it in; otherwise compile here.
    if row_security is None and principal is not None:
        from src.semantic.snapshot_resolver import row_security_binding_scope
        scope = row_security_binding_scope(
            bound_query, getattr(bound_query.logical_query, "composed_fact_group_id", None),
            model_label=bound_query.model.id,
        )
        row_security = await compile_row_security(
            bound_query.model.id, principal, db, connector=_connector,
            **({"model_scope": scope} if scope is not None else {}),
        )
    rls_bypass = bool(persona is not None and persona.bypass_row_security)
    from shared.semantic.join_planner import has_join_cycle
    from src.rewrite.dialect_resolution import touched_source_ids

    owner_columns = row_security.security_column_owners if has_active_rules(row_security) and not rls_bypass else ()
    joins = getattr(getattr(bound_query, "deployed_shape", None), "join_rows", ()) or ()
    if (render_dialect or owner_columns) and has_join_cycle(joins):
        # Dialect selection already propagates ambiguous paths. Reuse that
        # governed trace when an override skipped it or security added joins.
        await touched_source_ids(db, bound_query, security_column_owners=owner_columns)
    if has_active_rules(row_security) and not rls_bypass:
        # Bug-7033: RLS-active queries now attempt aggregate/pocket serving
        # when the security dimension columns are all present in the
        # candidate's grain. force_route="aggregate"/"pocket" is allowed
        # and honoured when an RLS-safe candidate exists; if no safe
        # candidate matches, the function falls back to source (or raises
        # if force was specified). See _route_with_row_security.
        return await _route_with_row_security(
            bound_query, db, row_security,
            target_dialect=_target_dialect_early,
            force_route=force_route,
            persona=persona,
            **({"source_update_probe": True} if source_update_probe else {}),
        )
    if not source_update_probe and rls_bypass and has_active_rules(row_security):
        active_rule_ids = row_security.active_rule_ids if row_security else []
        logger.info(
            "persona_bypass_row_security=true model_id=%s persona_id=%s "
            "rules_skipped=%s",
            bound_query.model.id,
            persona.id,
            ",".join(active_rule_ids),
        )
        await _record_rls_bypass_audit(
            db,
            bound_query=bound_query,
            principal=principal,
            persona=persona,
            rule_ids=list(active_rule_ids),
        )
    elif not source_update_probe and rls_bypass:
        # Bug-7046: the persona carries bypass_row_security=true but no active
        # RLS rules exist for this principal, so the flag is inert. It is still a
        # security-relevant configuration that deserves a durable, self-contained
        # audit record — emit an INFO event with rules_skipped=[] so a security
        # auditor sees the inert flag without cross-referencing persona config.
        logger.info(
            "persona_bypass_row_security=true (inert; no active RLS rules) "
            "model_id=%s persona_id=%s",
            bound_query.model.id,
            persona.id,
        )
        await _record_rls_bypass_audit(
            db,
            bound_query=bound_query,
            principal=principal,
            persona=persona,
            rule_ids=[],
            inert=True,
        )

    # Phase 5.2 — per-query force-live override. Skips aggregate and
    # pocket matching; row-security is handled earlier and unaffected.
    if force_route == "source":
        rewritten = await rewrite_for_source(
            bound_query, db, target_dialect=_target_dialect_early,
            allow_fanout=selected_group_requires_exact_grain(bound_query),
        )
        return RouteDecision(
            route_type="source",
            rewritten_query=rewritten,
            reason="force_route=source set on request; aggregate + pocket matchers bypassed",
            aggregate_id=None,
            pocket_id=None,
            target_dialect=_target_dialect_early,
            # Bug-8788: the caller explicitly chose live execution.
            # Do not log a miss — the matchers were deliberately bypassed
            # and the optimizer must not build shapes the user rejected.
            log_miss=False,
        )

    # Bug-6916: force_route="raw" no longer short-circuits before aggregate/
    # pocket matching.  The raw route was designed as a first choice for
    # ungrouped detail queries, but silently bypassed aggregates that could
    # serve the same shape — degrading aggregate hit rate for the most common
    # BI-tool pattern (initial table exploration).  Now the code continues
    # into the normal aggregate/pocket matching flow below.  If no fast path
    # matches, the raw-route fallback runs just before the final source
    # fallback (see the ``_raw_route_flag`` guard near the end of this
    # function).

    # Fallback path for structurally source-only queries: a disabled model,
    # disabled aggregations, or invalid semantic objects. Aggregates for invalid
    # objects are invalid too (the revalidator guarantees consistency), so
    # matching is skipped and a persistent alert is left for the modeller.
    structural = _structural_source_gate(bound_query)
    if structural is not None:
        _reject_incompatible_force(force_route, structural.why)
        if bound_query.uses_invalid_objects and not source_update_probe:
            await _record_query_fallback_alert(bound_query, db)
        rewritten = None
        route_type = "source"
        lq = bound_query.logical_query
        # Bug-11159: source-only serving still honours detail/schema requests.
        # Acceleration settings must not turn typed-NULL metadata projections
        # into time calculations or change the persona's field surface.
        if _ungrouped:
            rewritten = await _render_ungrouped_detail(
                bound_query, db, _ungrouped, target_dialect=_target_dialect_early,
            )
            if structural.skip_code == AggregateSkipReason.AGGREGATIONS_DISABLED:
                route_type = "raw"
        elif structural.skip_code == AggregateSkipReason.AGGREGATIONS_DISABLED and _raw_route_flag and not (
            lq.grain
            or lq.has_function_grain
            or lq.explicit_empty_grouping
            or lq.has_unresolvable_where
            or lq.has_unresolvable_order
            or lq.has_complex_sql
            or lq.has_distinct
            or bound_query.has_passthrough_expressions
            or lq.having_raw
            or any(e.agg_function or e.composable for e in lq.select_expressions)
        ):
            try:
                rewritten = await rewrite_for_raw(
                    bound_query, db, target_dialect=_target_dialect_early,
                )
                # The detail rows came from the raw renderer: label the route
                # it actually took (constitution 1.11).
                route_type = "raw"
            except RawRouteUnsupported:
                pass
        if rewritten is None:
            rewritten = await rewrite_for_source(
                bound_query, db, target_dialect=_target_dialect_early,
            )
        return RouteDecision(
            route_type=route_type,
            rewritten_query=rewritten,
            reason=structural.reason,
            aggregate_id=None,
            pocket_id=None,
            target_dialect=_target_dialect_early,
            aggregate_skipped_reasons=[structural.skip_code],
        )

    if _ungrouped:
        # An ungrouped detail-row query admitted above for the raw route
        # (force_route=raw). A named time-variant or calculated measure stays a
        # resolved measure, which is what makes it ungrouped. The raw renderer
        # decides its value for each row: a calculation over row values is
        # computed, and a measure without a per-row value is a typed NULL,
        # exactly as SELECT * does. Serve it there instead of rejecting a BI
        # client's table load (Power BI selects every catalogue column by name).
        # No matcher is consulted: an aggregate would collapse the detail rows.
        rewritten = await _render_ungrouped_detail(
            bound_query, db, _ungrouped, target_dialect=_target_dialect_early,
        )
        return RouteDecision(
            route_type="raw",
            rewritten_query=rewritten,
            reason="force_route=raw; ungrouped detail rows from the raw renderer",
            aggregate_id=None,
            pocket_id=None,
            target_dialect=_target_dialect_early,
        )

    # Phase 5 — derived-grain LIVE EXACT serving (spec §16 Phase 5, stages 4+5).
    # Precondition is the operational kill-switch
    # query.derived_expression_serving_enabled (default ON) — NOT a manual serve
    # gate; the actual authority is the per-relationship trust predicate (health).
    # Only a derived-grain query (inline expression key) with a proven EXACT
    # candidate is served here; every other case
    # returns None and continues to ordinary routing / source (byte-identical).
    # The RLS path has already handled applicable rules and the binder has
    # resolved columns over the persona's model. An explicit route skips the
    # derived attempt.
    derived_metadata_failed = False
    if force_route is None:
        try:
            _derived = await _try_derived_exact_route(
                bound_query, db, target_dialect=_target_dialect_early,
                **({"source_update_probe": True} if source_update_probe else {}),
            )
        except SQLAlchemyError:
            logger.warning("Derived aggregate metadata read failed", exc_info=True)
            derived_metadata_failed = True
        else:
            if _derived is not None:
                return _derived

    # F-004-08: ``force_route`` names a SPECIFIC fast path. Honour it by gating
    # which matcher runs:
    #   - force_route="pocket"    → run the pocket matcher only.
    #   - force_route="aggregate" → skip the pocket matcher entirely, so a
    #     matching pocket can never win over the forced aggregate (the bug:
    #     pocket matching ran before the force check, so force_route="aggregate"
    #     could silently return a POCKET route).
    # When neither matcher yields a route, the ``force_route in (...)`` guard
    # near the end raises NoAggregateMatchError, per the contract.
    if force_route == "pocket":
        pocket_result = await find_best_pocket(
            bound_query,
            db,
            persona_id=str(persona.id) if persona is not None else None,
            **({"source_update_probe": True} if source_update_probe else {}),
        )
        pocket = pocket_result.pocket
        pocket_skipped_reason = pocket_result.skipped_reason
    else:
        # Revival plan Lane 6 (owner decision D2): aggregates are tried before
        # pockets — coarsest sufficient aggregate first, then pockets, then the
        # source. The pocket matcher runs only after no aggregate served the query
        # (see ``_serve_pocket`` below the aggregate section). This reverses the
        # earlier pocket-first rule.
        pocket = None
        pocket_skipped_reason = None

    _target_dialect = _target_dialect_early
    pocket_parity_reasons: list[str] = []

    async def _serve_pocket(pocket) -> tuple[RouteDecision | None, Any]:
        """Serve ``pocket`` or report why it cannot (Bug-6976: unsafe rewrite)."""
        from src.routing.cross_connection_parity import (
            POCKET_SKIP_BEHAVIOUR_DIFFERS,
            parity_refusal,
        )

        parity_reason = await parity_refusal(bound_query, pocket, db, artifact_kind="pocket")
        if parity_reason:
            pocket_parity_reasons.append(f"Pocket {pocket.id} {parity_reason}")
            return None, POCKET_SKIP_BEHAVIOUR_DIFFERS  # constitution 4.17
        pocket_dialect = await _resolve_aggregate_target_dialect(pocket, db) or _target_dialect
        try:
            rewritten = rewrite_for_pocket(bound_query, pocket, pocket_dialect)
        except PocketRewriteUnsupported:
            # Bug-6976: a matched pocket whose rewrite is unsafe has NOT served
            # the query; routing continues to the source.
            return None, PocketSkipReason.REWRITE_UNSAFE
        return RouteDecision(
                route_type="pocket",
                rewritten_query=rewritten,
                reason=f"Matched pocket {pocket.id} (fingerprint + predicate subset)",
                aggregate_id=None,
                pocket_id=str(pocket.id),
                # F-004-14: the pocket SQL is rendered with ``pocket_dialect`` (the
                # pocket's own target connection), so the RouteDecision must carry
                # that same dialect — not the SOURCE dialect — for logging and any
                # downstream dialect-aware handling. The aggregate branch already
                # uses ``agg_dialect`` correctly; this mirrors it. Execution is
                # unaffected (the executor resolves the pocket's own connection),
                # but the propagated metadata was wrong when pocket target != source.
                target_dialect=pocket_dialect,
                source_dialect=_target_dialect,
                # Bug-8455: bind the decision to the generation the matcher
                # admitted, so the execution-time guard re-proves THAT build
                # rather than whatever is live by then. The containment proof
                # (query subset-of pocket) is not re-run at execution time, so
                # without this stamp a definition edit + complete refresh inside
                # the routing tail is undetectable.
                admitted_generation=pocket_generation_of(pocket),
            ), None

    if pocket is not None:
        pocket_decision, unsafe = await _serve_pocket(pocket)
        if pocket_decision is not None:
            return pocket_decision
        pocket = None
        pocket_skipped_reason = unsafe

    # F-004-08: under force_route="pocket" the aggregate matcher is skipped so a
    # matching aggregate can never win over the forced (but unmatched) pocket —
    # the ``force_route in (...)`` guard below then raises rather than silently
    # returning an aggregate route the caller did not ask for.
    #
    # Bug-6916 safety: when force_route="raw" (ungrouped detail-row query) and
    # the query has no GROUP BY grain, skip the aggregate matcher.  Aggregates
    # store pre-grouped data; serving an ungrouped SELECT from an aggregate
    # would collapse detail rows into aggregated totals — wrong cardinality.
    # Pockets CAN serve detail rows (no aggregation), so pocket matching above
    # is safe.  When the query DOES have a grain (e.g. ungrouped classification
    # was wrong, or it has explicit aggregate functions), the aggregate matcher
    # runs as normal to maximise hit rate.
    _skip_agg_for_raw = (
        _raw_route_flag
        and not bound_query.logical_query.grain
    )
    agg_result = None
    late_skip_reason: str | None = None
    if force_route == "pocket" or _skip_agg_for_raw or derived_metadata_failed:
        aggregate = None
        # A forced pocket raises below when no pocket serves; a detail-row
        # request that reaches the source records why no aggregate was tried.
        agg_skip_reasons = None
        if derived_metadata_failed:
            agg_skip_reasons = [AggregateSkipReason.METADATA_UNAVAILABLE]
        elif _skip_agg_for_raw:
            agg_skip_reasons = [AggregateSkipReason.RAW_DETAIL_ROWS]
        agg_required_grain = None
        agg_requires_exact_grain = None
        agg_grouped_grain = None
        agg_required_statistics = None
    else:
        agg_query, agg_result = await _match_aggregate(
            bound_query,
            db,
            **({"source_update_probe": True} if source_update_probe else {}),
        )
        aggregate = agg_result.aggregate
        agg_skip_reasons = agg_result.skip_reasons or None
        # NOT ``or None``: ``[]`` is a meaningful answer (the matcher required
        # no grain) and must reach the miss-logger intact. Only ``None`` --
        # which the matcher sets when it early-returned before computing the
        # grain -- may fall back to the logger's own derivation.
        agg_required_grain = getattr(agg_result, "required_grain", None)
        agg_requires_exact_grain = getattr(agg_result, "requires_exact_grain", None)
        agg_grouped_grain = getattr(agg_result, "grouped_grain", None)
        agg_required_statistics = getattr(agg_result, "required_statistics", None)

    _filter_missing = list(
        getattr(agg_result, "filter_columns_missing", None) or []
    ) if agg_result is not None else []

    # Bug-5197: pass the canonical name map from the matcher to the
    # validator so filter dimension canonicalization is consistent.
    _agg_name_to_canonical = getattr(agg_result, "name_to_canonical", None) if agg_result is not None else None
    _agg_logical_to_grain = (
        getattr(agg_result, "logical_to_aggregate_grain", None)
        if agg_result is not None
        else None
    )
    _agg_calc_expandable = (
        getattr(agg_result, "calc_expandable_measures", None)
        if agg_result is not None
        else None
    )
    if aggregate is not None:
        valid, reason = validate_aggregate_route(
            agg_query,
            aggregate,
            name_to_canonical=_agg_name_to_canonical,
            logical_to_aggregate_grain=_agg_logical_to_grain,
        )
        if valid:
            agg_dialect, source_dialect, parity_reason, late_skip_reason = await _check_aggregate_connection(
                agg_query, aggregate, db, _target_dialect,
            )
            if parity_reason:
                fallback_reason = f"Aggregate {aggregate.id} {parity_reason}"
            else:
                try:
                    rewritten = rewrite_for_aggregate(
                        agg_query,
                        aggregate,
                        agg_dialect,
                        logical_to_aggregate_grain=_agg_logical_to_grain,
                        calc_expandable_measures=_agg_calc_expandable,
                        source_dialect=source_dialect,
                    )
                except AggregateRewriteUnsupported as exc:
                    # Defence-in-depth: the matcher should already have refused
                    # an aggregate that cannot serve this shape, but if one
                    # reaches the rewriter (e.g. a HAVING stat the aggregate
                    # does not store, F-004-04), fall back to source rather
                    # than emitting silently-wrong SQL.
                    fallback_reason = (
                        f"Aggregate {aggregate.id} cannot serve query shape: {exc}"
                    )
                    late_skip_reason = AggregateSkipReason.REWRITE_UNSUPPORTED
                else:
                    # Bug-5195: the hit credit is deferred to the caller so
                    # it can be applied ONLY after the routed query executes
                    # successfully. ``pending_hit_credit`` carries the
                    # aggregate object; the caller calls
                    # ``record_aggregate_hit(decision.pending_hit_credit, db)``
                    # after a successful execute and skips it on failure.
                    # All execution endpoints (routes.py execute_with_observation,
                    # which plugin.py and headless.py both delegate to) consume
                    # ``pending_hit_credit`` post-success — no pre-execution
                    # credit here.
                    return RouteDecision(
                        route_type="aggregate",
                        rewritten_query=rewritten,
                        reason=f"Matched aggregate {aggregate.id} (grain={aggregate.grain})",
                        aggregate_id=str(aggregate.id),
                        pocket_id=None,
                        pocket_skipped_reason=pocket_skipped_reason,
                        target_dialect=agg_dialect,
                        source_dialect=_target_dialect,
                        pending_hit_credit=aggregate,
                        # Bug-8457: bind to the admitted generation; see the
                        # pocket site above and routing/artifact_generation_guard.
                        admitted_generation=aggregate_generation_of(aggregate),
                        required_grain=agg_required_grain,
                        requires_exact_grain=agg_requires_exact_grain,
                        grouped_grain=agg_grouped_grain,
                        required_statistics=agg_required_statistics,
                        admission_skipped_reasons=list(agg_skip_reasons or []),
                        admission_filter_columns_missing=list(_filter_missing),
                    )
        else:
            # Validation failed — fall through to source with the validation reason
            fallback_reason = f"Aggregate {aggregate.id} rejected: {reason}"
            late_skip_reason = AggregateSkipReason.EXACTNESS_REJECTED
    else:
        fallback_reason = "No active aggregate covers the requested grain and measures"
        if AggregateSkipReason.PERIOD_VARIANT_UNPROVEN in (agg_skip_reasons or ()):
            fallback_reason = "The source calculates time comparisons over the governed model"
        elif AggregateSkipReason.METADATA_UNAVAILABLE in (agg_skip_reasons or ()):
            fallback_reason = AGGREGATE_METADATA_UNAVAILABLE_REASON
        if _filter_missing:
            fallback_reason += (
                " (filter column missing: " + ", ".join(_filter_missing) + ")"
            )
    if agg_result is not None:
        agg_skip_reasons = _miss_skip_reasons(agg_skip_reasons, late_skip_reason)

    # Bug-7601: decay the estimated_hit_rate for an aggregate that was
    # matched (candidate found) but ultimately not served (validation,
    # percentile gate, or rewriter rejected it).  Without this miss-decay
    # leg the hit-only EMA saturates near 1.0 after ~30 lifetime hits,
    # degrading eviction/retirement ranking.
    metadata_failed = AggregateSkipReason.METADATA_UNAVAILABLE in (agg_skip_reasons or ())
    if (
        not source_update_probe and aggregate is not None
        and fallback_reason and not metadata_failed
    ):
        await record_aggregate_miss(aggregate, db)

    # Lane 6 (D2): pockets are the next candidate once no aggregate served.
    if force_route not in ("aggregate", "pocket") and not metadata_failed:
        pocket_result = await find_best_pocket(
            bound_query,
            db,
            persona_id=str(persona.id) if persona is not None else None,
            **({"source_update_probe": True} if source_update_probe else {}),
        )
        pocket_skipped_reason = pocket_result.skipped_reason
        if pocket_result.pocket is not None:
            pocket_decision, unsafe = await _serve_pocket(pocket_result.pocket)
            if pocket_decision is not None:
                pocket_decision.admission_skipped_reasons = list(agg_skip_reasons or [])
                pocket_decision.admission_filter_columns_missing = list(_filter_missing)
                return pocket_decision
            pocket_skipped_reason = unsafe

    # Bug-13102: retain the pocket owner's measured refusal in the explanation.
    if pocket_parity_reasons:
        fallback_reason = "; ".join([fallback_reason, *pocket_parity_reasons])

    if force_route in ("aggregate", "pocket"):
        details: list[str] = []
        if fallback_reason:
            details.append(fallback_reason)
        if force_route == "aggregate" and agg_skip_reasons:
            details.append(
                "aggregate skip reasons: " + ", ".join(str(r) for r in agg_skip_reasons)
            )
        if force_route == "pocket" and pocket_skipped_reason:
            details.append(f"pocket skip reason: {pocket_skipped_reason}")
        detail_text = " ".join(details).strip()
        if detail_text:
            detail_text = f" Route-specific reason: {detail_text}."
        raise NoAggregateMatchError(
            f"force_route={force_route!r} but no matching aggregate or pocket was found. "
            "Remove force_route or create an aggregate for this query shape."
            f"{detail_text}"
        )

    # Bug-6916: when the gateway requested the raw route and no aggregate/
    # pocket could serve the query, attempt the raw rewriter before falling
    # back to source.  The raw builder renders ungrouped flat-row detail
    # queries; it cannot handle complex WHERE or unresolvable predicates
    # (Bug-5880), in which case the source rewrite is the safe final fallback.
    if _raw_route_flag and not metadata_failed:
        _raw_fallback = None
        if getattr(bound_query.logical_query, "has_unresolvable_where", False) or getattr(
            bound_query.logical_query, "has_complex_sql", False
        ):
            _raw_fallback = "WHERE clause not fully representable as semantic filters"
        else:
            try:
                rewritten = await rewrite_for_raw(bound_query, db, target_dialect=_target_dialect)
                return RouteDecision(
                    route_type="raw",
                    rewritten_query=rewritten,
                    reason=(
                        "force_route=raw; no aggregate/pocket matched — "
                        "ungrouped flat-row query served via raw route"
                    ),
                    aggregate_id=None,
                    pocket_id=None,
                    pocket_skipped_reason=pocket_skipped_reason,
                    aggregate_skipped_reasons=agg_skip_reasons,
                    target_dialect=_target_dialect,
                )
            except RawRouteUnsupported as e:
                _raw_fallback = str(e)
        rewritten = await rewrite_for_source(
            bound_query, db, target_dialect=_target_dialect,
            allow_fanout=selected_group_requires_exact_grain(bound_query),
        )
        return RouteDecision(
            route_type="source",
            rewritten_query=rewritten,
            reason=f"force_route=raw fell back to source: {_raw_fallback}",
            aggregate_id=None,
            pocket_id=None,
            pocket_skipped_reason=pocket_skipped_reason,
            aggregate_skipped_reasons=agg_skip_reasons,
            target_dialect=_target_dialect,
            # Bug-8800: this is a SOURCE decision reached after the matcher ran
            # (it carries that run's ``aggregate_skipped_reasons``), so the
            # miss-log must record the grain the MATCHER required, exactly as
            # the terminal source return below does. Omitting it silently
            # reverts this one path to ``log_query_miss``'s independent
            # ``sorted(set(lq.grain) | filter_dims)`` derivation — which is the
            # divergence Bug-8800 exists to close, and which drops the DISTINCT
            # fallback and DATE_TRUNC substitutions the matcher applied.
            required_grain=agg_required_grain,
            requires_exact_grain=agg_requires_exact_grain,
            grouped_grain=agg_grouped_grain,
            required_statistics=agg_required_statistics,
            filter_columns_missing=_filter_missing,
        )

    rewritten = await rewrite_for_source(
        bound_query, db, target_dialect=_target_dialect,
        allow_fanout=selected_group_requires_exact_grain(bound_query),
    )
    return RouteDecision(
        route_type="source",
        rewritten_query=rewritten,
        reason=fallback_reason,
        aggregate_id=None,
        pocket_id=None,
        pocket_skipped_reason=pocket_skipped_reason,
        aggregate_skipped_reasons=agg_skip_reasons,
        target_dialect=_target_dialect,
        required_grain=agg_required_grain,
        requires_exact_grain=agg_requires_exact_grain,
        grouped_grain=agg_grouped_grain,
        required_statistics=agg_required_statistics,
        filter_columns_missing=_filter_missing,
    )


def _build_measure_requests(bound_query: BoundQuery) -> "list[DerivedMeasureRequest] | None":
    """Map the query's requested measures to DerivedMeasureRequest(name, stat).

    The statistic MUST come from the query's EXPLICIT aggregate function, not the
    measure's ``default_agg`` — an explicit ``SUM(latency)`` over a measure whose
    default is ``p50`` must request ``sum``, or the derived route would serve the
    stored median under the SUM alias (Bug-7780 parity: the explicit function
    wins). Returns None on ANY shape this simple mapping cannot faithfully carry
    (composable/passthrough expressions, a literal COUNT that is not COUNT(*), or a
    measure requested with two different explicit stats) so the caller falls back
    to source rather than guessing. An empty measure list also returns None (a
    query with no measure never takes the derived route).
    """
    from src.routing.derived_expression_proof import MeasureRequest as DerivedMeasureRequest

    lq = bound_query.logical_query
    select_exprs = list(getattr(lq, "select_expressions", []) or [])

    for expr in select_exprs:
        # A composable aggregate expression (SUM(a)/SUM(b), CASE over SUMs) is not a
        # single stat this exact read can serve — bail to source.
        if getattr(expr, "composable", False):
            return None
        # The served derived GROUP-BY key is ALSO projected as a ``passthrough``
        # SELECT item (you always ``SELECT DATE_TRUNC(...)`` the key you group
        # by) — a NON-aggregate projected expression. The exact read serves it
        # as a KEY, so it must NOT bail here (bailing on it made the whole
        # feature unreachable). Only a passthrough carrying AGGREGATE content (a
        # compound/embedded aggregate this single-stat exact read cannot map) is
        # a disqualifying passthrough -> bail to source. A projected key
        # expression carries no agg_function / agg_functions.
        if expr.classification == "passthrough" and (
            getattr(expr, "agg_function", None)
            or getattr(expr, "agg_functions", None)
        ):
            return None

    # Key case-insensitively: the binder resolves measures case-insensitively
    # (measure_map_lower), so the query's spelling (SUM(revenue)) and the
    # model's canonical name (Revenue) can differ. Without the fold, the
    # explicit stat is not found by ``m.name`` and default_agg leaks through —
    # serving e.g. a stored median under an explicit SUM (Bug-7780 regression).
    explicit: dict[str, str] = {}
    for name, stat in select_stat_pairs(bound_query):
        if explicit.setdefault(name.lower(), stat) != stat:
            # Same measure requested with two different explicit stats — the
            # single-stat exact read cannot serve both; source-route.
            return None

    out: list[DerivedMeasureRequest] = []
    for m in getattr(bound_query, "resolved_measures", []) or []:
        # Prefer the query's explicit stat (matched case-insensitively); fall
        # back to default_agg for a bare measure reference.
        stat = explicit.get(str(m.name).lower()) or default_aggregation(m)
        out.append(DerivedMeasureRequest(measure_name=m.name, requested_stat=stat))
    # A COUNT(*) that resolves to no named measure still needs serving.
    if "__row_count" in explicit and not any(
        mr.measure_name == "__row_count" for mr in out
    ):
        out.append(DerivedMeasureRequest(measure_name="__row_count", requested_stat="count"))
    if not out:
        return None
    return out


async def _persona_restricted_column_ids(
    persona: Persona | None, db: AsyncSession,
) -> frozenset[str]:
    """Read the live column restrictions for the governed surface cache."""
    if persona is None:
        return frozenset()
    return frozenset(str(c) for c in await restricted_column_ids(db, persona.id))


async def _try_derived_exact_route(
    bound_query: BoundQuery,
    db: AsyncSession,
    *,
    target_dialect: str | None,
    source_update_probe: bool = False,
) -> RouteDecision | None:
    """Phase-5 LIVE derived-grain EXACT serving (spec §16 Phase 5, stages 4+5).

    Returns an aggregate-backed ``RouteDecision`` ONLY when ALL hold:
      - ``query.derived_expression_serving_enabled`` is ON (the operational
        kill-switch, DEFAULT ON — spec architecture_derived-grain-operational-
        serving.md §A). OFF -> None, byte-identical routing. This is a safety
        valve, not a turn-on gate: serving still requires the per-relationship
        trust predicate to pass over CURRENT health (VERIFIED artifact-local
        evidence bound to the active run);
      - the query is a derived-grain shape (a bound derived expression in GROUP BY);
      - the aggregate was built for the deployed model version and has a physical
        identity (the same shared gate the matcher applies);
      - some active aggregate's Phase-3 manifest yields a ``DerivedServeProof`` with
        verdict ``EXACT`` (exact expression-key identity), and the aggregate
        satisfies the request's freshness requirements;
      - the exact direct-read rewrite (§8.2) succeeds.
    An aggregate is a model object with no persona, so any persona's query may
    use it. Candidates are tried in the shared serving order
    (``shared/aggregate_selection.py``), so equal candidates resolve as the
    matcher resolves them.
    Returning None leaves the decision to ordinary governed routing. The router
    has handled applicable RLS and receives only persona-scoped bindings.
    """
    from shared.config.resolver import get_setting
    from src.rewrite.derived_exact import (
        AggregateRewriteUnsupported,
        rewrite_for_derived_exact,
    )
    from src.routing.cross_connection_parity import artifact_connection_set, parity_refusal
    from src.routing.derived_serving import (
        build_query_key_requests,
        try_build_exact_proof,
    )
    from src.semantic.binder import load_active_aggregates

    lq = bound_query.logical_query

    # I10 fail-closed: ANY error in the derived attempt must fall back to source,
    # never surface as a 500 or alter ordinary routing. The whole body is wrapped;
    # the only non-None return is a fully-built EXACT RouteDecision.
    try:
        # SELECT * bail: a star query expands to every model measure at default_agg
        # and records no explicit SELECT items, so the exact-read SELECT-shape guard
        # (which returns early on empty select_expressions) cannot vet it — serving
        # it would fabricate a (key, all-measures) answer for SQL the source may
        # reject (ungrouped columns). A star derived-grain query routes to source.
        if getattr(lq, "select_star", False):
            return None

        # Cheap shape gate: only a derived-grain query is a candidate.
        if not build_query_key_requests(bound_query):
            return None

        if statement_time_comparisons(bound_query):
            return None

        # Complex-SQL / window / CTE bail (genuinely unservable shapes — their
        # WHERE/window/CTE semantics cannot be reconstructed by an exact direct
        # read, so serving them would drop inner predicates or windows).
        #
        # Do NOT bail on ``has_passthrough_expressions`` here: the binder sets that
        # flag TRUE for every function-grain query (binder.py: has_function_grain
        # -> has_passthrough), which is precisely the derived-serving target shape.
        # Bailing on it made the whole feature unreachable. The genuinely-unservable
        # passthrough cases (compound-aggregate expressions) are caught downstream:
        # _build_measure_requests returns None on a composable/unmappable measure,
        # and the exact rewrite fails closed on any measure it cannot map. The
        # complex-SQL/window/CTE flags above still catch the unsafe passthrough
        # shapes (those set has_complex_sql, not merely has_function_grain).
        if (
            getattr(lq, "has_complex_sql", False)
            or getattr(lq, "has_window_functions", False)
            or getattr(lq, "has_window_aggregate", False)
            or getattr(lq, "cte_aliases", None)
        ):
            return None

        # Percentile-exactness gate (same as the ordinary route, Bug-987/6095): a
        # query requesting an exact percentile must not be served from an aggregate
        # whose quantile columns are approximate (e.g. BigQuery APPROX_QUANTILES) or
        # cross-engine-unmaterialised. Resolved per-candidate below.
        async with _aggregate_metadata_savepoint(db):
            # An unreadable system switch must respect an operator's OFF.
            from shared.db.session import get_system_db

            try:
                serving_enabled = False
                async for system_db in get_system_db():
                    serving_enabled = bool(await get_setting(
                        "query.derived_expression_serving_enabled",
                        system_session=system_db,
                    ))
                    break
            except Exception:
                logger.warning(
                    "derived serving kill-switch read failed for model %s; derived-grain "
                    "serving is OFF until the setting can be read, and the query uses "
                    "ordinary routing",
                    getattr(bound_query.model, "id", "?"), exc_info=True,
                )
                return None
            if not serving_enabled:
                return None

            _uses_percentile = await _query_uses_percentile(bound_query, db)

            measures = _build_measure_requests(bound_query)
            if not measures:
                return None

            model = bound_query.model
            deployed_version_id = getattr(model, "deployed_version_id", None)
            if deployed_version_id is None:
                return None
            deploy_epoch = getattr(model, "deploy_epoch", None)

            aggregates = await load_active_aggregates(
                model.id, db, **({"source_update_probe": True} if source_update_probe else {}),
            )
            # EXACT admits no extra keys. Use the matcher's refresh and ID
            # tie-breakers among candidates built for the bound deployment.
            candidates = sorted(
                (
                    agg for agg in aggregates
                    if evaluate_identity_legality(
                        deployed_version_id=deployed_version_id,
                        deploy_epoch=deploy_epoch,
                        built_for_version_id=serving_pair(agg)[0],
                        built_for_epoch=serving_pair(agg)[1],
                        physical_table_name=agg.physical_table_name,
                        target_id=getattr(agg, "target_id", None),
                    ).ok
                ),
                key=lambda agg: selection_key(
                    extra_dimension_count=0,
                    last_refreshed_at=getattr(agg, "last_refreshed_at", None),
                    aggregate_id=agg.id,
                ),
            )
            # Bug-8664 (round-1 review finding 1): this route is the THIRD producer of
            # an aggregate RouteDecision and it runs BEFORE ``find_best_aggregate``, so
            # wiring the row-population gate into the matcher alone left it serving
            # with no proof at all. Worked example on the reviewer's shape: an
            # aggregate whose grain pulled in an INNER-joined relation answered 140
            # where the query's own elided source plan answers 390. Same shared
            # checker the matcher uses — never a second copy.
            _population = AggregatePopulationChecker(bound_query, db)
            now = datetime.now(timezone.utc)
            connections = None
            for agg in candidates:
                proof = await try_build_exact_proof(
                    db=db, bound_query=bound_query, agg=agg, measures=measures, now=now,
                )
                if proof is None:
                    continue
                if not (await _population.proven(agg))[0]:
                    continue
                if connections is None:
                    connections = await artifact_connection_set(
                        model, db, target_ids={
                            candidate.target_id for candidate in candidates
                            if getattr(candidate, "target_id", None) is not None
                        },
                    )
                source, targets = connections
                source_dialect = _connection_dialect(source)
                if source_dialect is None:
                    return None
                target_id = getattr(agg, "target_id", None)
                target = targets.get(target_id) if target_id is not None else source
                agg_dialect = (
                    _connection_dialect(target) if target_id is not None
                    else target_dialect or source_dialect
                )
                if agg_dialect is None:
                    continue
                if await parity_refusal(bound_query, agg, db, connections=(source, target)):
                    continue
                if _uses_percentile and not quantile_materialization_is_exact(source_dialect, agg_dialect):
                    continue
                try:
                    rewritten = rewrite_for_derived_exact(
                        bound_query=bound_query, aggregate=agg,
                        proof=proof, target_dialect=agg_dialect,
                    )
                except AggregateRewriteUnsupported:
                    # This candidate cannot be faithfully served; try the next, else source.
                    continue
                return RouteDecision(
                    route_type="aggregate",
                    rewritten_query=rewritten,
                    reason=(
                        f"Derived-grain EXACT serve from aggregate {agg.id} "
                        f"(verdict={proof.verdict}); "
                        f"reasons={','.join(proof.reason_codes) or 'none'}"
                    ),
                    aggregate_id=str(agg.id),
                    pocket_id=None,
                    target_dialect=agg_dialect,
                    source_dialect=target_dialect,
                    pending_hit_credit=agg,
                    # The EXACT proof identifies the stored expression keys; raw SQL is not a grain witness.
                    required_grain=list(getattr(agg, "grain", None) or []),
                    grouped_grain=list(getattr(agg, "grain", None) or []),
                    requires_exact_grain=True,
                    required_statistics=[(r.measure_name, r.requested_stat) for r in measures],
                    # Bug-8457: bind to the admitted generation (derived-exact
                    # serve reads the same physical artifact).
                    admitted_generation=aggregate_generation_of(agg),
                )
            return None
    except SQLAlchemyError:
        raise
    except Exception:  # noqa: BLE001 — I10: any doubt routes to source.
        logger.warning(
            "derived exact route attempt failed for model %s; routing to source",
            getattr(bound_query.model, "id", "?"), exc_info=True,
        )
        return None


def _aggregate_is_rls_safe(
    aggregate, compiled: CompiledPredicate,
) -> bool:
    """Admission and execution share the same bound column mapping proof.

    Pure: the original source predicate is also needed for source fallback.
    """
    return bool(_rls_security_col_physical_map(aggregate, compiled))


def owner_key(physical: str) -> tuple[str, ...]:
    """Identity of a registered owner, read as its governed FROM clause reads it."""
    if not physical:
        return ()
    from shared.connector_qualify import registered_relation

    return tuple(part.name for part in registered_relation(physical).parts)


def column_owner_key(column) -> tuple[str, ...]:
    """The owner parts of a parsed predicate column, exactly as parsed."""
    return tuple(part.name for part in column.parts[:-1])


def _rls_security_bindings(compiled: CompiledPredicate) -> tuple[tuple[str, str, str], ...] | None:
    """Admit the same bound security references for both artifact types."""
    columns = tuple(compiled.security_dimension_columns or ())
    if not columns or compiled.mapping_source_ids:
        return None
    bindings = tuple(getattr(compiled, "security_dimension_bindings", ()) or ()) or tuple(
        (column, column, "") for column in columns
    )
    return bindings if {source for _, source, _ in bindings} == set(columns) else None


def _rls_security_col_physical_map(
    aggregate, compiled: CompiledPredicate,
) -> dict[tuple[tuple[str, ...], str], str]:
    return _rls_security_col_physical_map_with_reason(aggregate, compiled)[0]


def _rls_security_col_physical_map_with_reason(
    aggregate, compiled: CompiledPredicate,
) -> tuple[dict[tuple[tuple[str, ...], str], str], str | None]:
    """Prove and map source predicate columns to stored aggregate columns.

    Bug-12059: source column names are SQL references, never grain identity.
    Compose the compiler's bound dimension with the existing stored layout.
    Empty means unprovable, including mapping subqueries that need the source.
    Legacy unscoped predicates declare identical semantic/source names.
    """
    bindings = _rls_security_bindings(compiled)
    if bindings is None:
        if compiled.mapping_source_ids:
            return {}, "row-security uses a source mapping table"
        return {}, "row-security has no pinned security column binding"
    from src.rewrite.aggregate import AggregateRewriteUnsupported, _build_dim_phys_lookup
    try:
        dim_phys = _build_dim_phys_lookup(aggregate)
    except AggregateRewriteUnsupported:
        return {}, "aggregate grain layout is invalid"
    result: dict[tuple[tuple[str, ...], str], str] = {}
    for dimension, source, owner in bindings:
        stored = dim_phys.get(dimension)
        reference = (owner_key(owner), source)
        if not stored:
            return {}, "row-security column is absent from aggregate grain"
        if reference in result and result[reference] != stored:
            return {}, "row-security column mapping to aggregate grain is ambiguous"
        result[reference] = stored
    return result, None


def _pocket_projects_all_columns(
    defining_sql: str | None, *, statement: exp.Expression | None = None,
) -> bool:
    """True iff the pocket's defining SQL is a provable ROW-preserving
    ``SELECT * FROM <table> [WHERE <simple preds>]`` — the only shape that
    guarantees the pocket contains EVERY row of its predicate slice (so the
    matcher's ``query ⊆ pocket`` containment holds) and drops no columns.

    Bug-8018: this is a ROUTE-TIME re-verification (column coverage itself is
    proven separately against the pocket's ``row_manifest`` — see
    ``_pocket_is_rls_safe``). It uses a POSITIVE whitelist (Bug-8018 review [C]):
    a bare ``*`` projection, a single plain physical-table FROM, an optional
    WHERE, and NOTHING else. Anything that reduces rows (LIMIT / OFFSET /
    DISTINCT / GROUP BY / QUALIFY / TABLESAMPLE), reorders/windows, expands rows
    (LATERAL / JOIN / comma-join), drops columns (projection list / ``t.*`` /
    ``* EXCEPT/REPLACE`` / derived-FROM / CTE), or reads a non-table source
    (table functions) is rejected. Fail closed on missing/unparseable.
    """
    if not defining_sql:
        return False
    import re as _re
    import sqlglot as _sg
    from sqlglot import exp as _exp
    # Defensive belt (dialect-independent): some read dialects (e.g. postgres)
    # silently DROP a ``* EXCEPT/REPLACE`` star modifier during parse. Reject if
    # the projection text (between SELECT and the first FROM) carries one.
    _head = _re.split(r"\bfrom\b", defining_sql, maxsplit=1, flags=_re.IGNORECASE)[0]
    if _re.search(r"\b(except|replace)\b", _head, flags=_re.IGNORECASE):
        return False
    tree = statement
    if tree is None:
        try:
            tree = _sg.parse_one(defining_sql, read="postgres")
        except Exception:
            try:
                tree = _sg.parse_one(defining_sql)
            except Exception:
                return False
    if tree is None or not isinstance(tree, _exp.Select):
        return False
    # POSITIVE whitelist: the ONLY truthy Select args allowed are the projection
    # (``expressions``), the ``FROM`` (``from``/``from_`` across sqlglot versions),
    # and an optional ``WHERE``. Any other truthy arg — ``limit``, ``offset``,
    # ``order``, ``group``, ``distinct``, ``qualify``, ``windows``, ``with``/
    # ``with_``, ``laterals``, set-op modifiers — means the pocket is NOT a
    # row-preserving full slice, so reject.
    _allowed = {"expressions", "from", "from_", "where"}
    for _k, _v in tree.args.items():
        if _v in (None, [], False, "", {}):
            continue
        if _k not in _allowed:
            return False
    # Exactly one physical table scan (rejects comma/JOIN, derived-FROM subquery,
    # CTE refs, and any WHERE-subquery multi-source shape).
    if len(list(tree.find_all(_exp.Table))) != 1:
        return False
    _from = tree.find(_exp.From)
    _from_t = getattr(_from, "this", None) if _from is not None else None
    # The sole FROM must be a plain NAMED physical table: never a derived table
    # (``exp.Subquery``) and never a table function (``FROM generate_series(...)``
    # whose ``this`` is a function node, not an ``Identifier``), and it must carry
    # no TABLESAMPLE (which materialises a random subset -> wrong numbers).
    if not isinstance(_from_t, _exp.Table):
        return False
    if not isinstance(getattr(_from_t, "this", None), _exp.Identifier):
        return False
    # Reject row-reducing / dialect-quirk FROM modifiers (Bug-8018 review [5]):
    # PG ``ONLY`` (inheritance exclusion), TABLESAMPLE/``SAMPLE`` (random subset),
    # ``PARTITION`` selection, and ANY table alias — a row-preserving pocket is a
    # bare ``FROM <table>`` with none of these (some parse as a bogus alias under
    # ``read="postgres"``, hiding a row-reducing clause).
    if (
        _from_t.args.get("only")
        or _from_t.args.get("sample")
        or _from_t.args.get("partition")
        or _from_t.args.get("alias")
    ):
        return False
    # The single projection must be a modifier-free bare ``*`` (``exp.Star``).
    # ``t.*`` parses to ``exp.Column(this=Star)`` (rejected), ``* EXCEPT/REPLACE``
    # carries args that drop/transform columns (rejected).
    projections = tree.expressions
    if len(projections) != 1:
        return False
    proj = projections[0]
    if not isinstance(proj, _exp.Star):
        return False
    if proj.args.get("except") or proj.args.get("replace"):
        return False
    return True


def _pocket_materialised_columns(pocket) -> set[str] | None:
    """EXACT-CASE set of the column names a pocket ACTUALLY materialised, read
    from its authoritative ``row_manifest`` (spec §5.2: "ordered materialised
    column descriptors").

    Bug-8458: this docstring previously said "Lowercased set", which the code
    has never done and must never do. The injected row-security predicate quotes
    the security column case-sensitively (``quote_identifier``), so folding case
    here would ACCEPT a pocket whose column differs only by case and then fail
    at the database. Exact matching is what makes a case-only mismatch fall back
    to source. Do not "fix" the code to match prose — see the Bug-8018 review [4]
    note at the ``out.add`` line below.

    Each descriptor's output name is
    ``logical_name or physical_column`` — the name the pocket TABLE physically
    exposes (semantic alias for a persona-star build, physical name for a
    plain-star build).

    Returns ``None`` when the manifest (or its ``columns`` list) is absent — the
    fail-closed signal that we CANNOT prove the pocket's contents. A pocket is a
    branch-dependent VISIBLE projection, NOT a physical ``SELECT *`` of every
    model column, so the model shape cannot be substituted for this (Bug-8018
    review [A]): a hidden or joined-table security column can be absent from the
    pocket even when it is a valid model column.
    """
    manifest = getattr(pocket, "row_manifest", None)
    if not isinstance(manifest, dict):
        return None
    # Bug-8018 review [1]: the manifest must describe THIS pocket's LIVE build. A
    # refresh can flip status="fresh" while ``advance_artifact_manifest`` threw
    # (it is wrapped in a bare except -> warning), leaving the PREVIOUS build's
    # manifest in place — which could name a column the new build dropped and
    # false-accept into a 502. Bind the manifest to the pocket's active refresh
    # run and to a manifest version this router understands; fail closed
    # otherwise (source route).
    try:
        from shared.semantic.artifact_manifest import (
            MANIFEST_VERSION as _MANIFEST_VERSION,
        )
    except Exception:
        return None
    active_run = getattr(pocket, "active_refresh_run_id", None)
    if not active_run or str(manifest.get("build_refresh_run_id") or "") != str(active_run):
        return None
    if manifest.get("manifest_version") != _MANIFEST_VERSION:
        return None
    cols = manifest.get("columns")
    if not cols or not isinstance(cols, (list, tuple)):
        return None
    out: set[str] = set()
    for c in cols:
        if not isinstance(c, dict):
            return None  # malformed manifest -> fail closed
        name = c.get("logical_name") or c.get("physical_column")
        if name:
            # Bug-8018 review [4]: preserve EXACT case. The injected predicate
            # quotes the security column case-sensitively (``quote_identifier``),
            # so a case-only mismatch would pass a lowercased gate then fail at
            # the DB. Exact matching makes a mismatch fail closed to source.
            out.add(str(name))
    return out or None


def _pocket_security_output_map(
    pocket, compiled: CompiledPredicate,
    *, definition_statement: exp.Expression | None = None,
) -> dict[tuple[tuple[str, ...], str], str] | None:
    """Prove each source RLS binding names the corresponding pocket output.

    The manifest lists names exposed by the materialized table, which can be
    semantic aliases rather than physical source columns. Keep the compiler's
    (semantic, physical, owner) binding intact. The current manifest proves
    output names, not semantic-to-source lineage, so only an identity semantic
    and physical name can be proved against it. Refuse alias remapping until the
    producer carries authoritative lineage.
    """
    bindings = _rls_security_bindings(compiled)
    if bindings is None:
        return None
    if len({owner_key(owner) for _, _, owner in bindings if owner}) > 1:
        return None
    if not _pocket_projects_all_columns(
        getattr(pocket, "defining_sql", None), statement=definition_statement,
    ):
        return None
    materialised = _pocket_materialised_columns(pocket)
    if materialised is None:
        return None

    output_map: dict[tuple[tuple[str, ...], str], str] = {}
    for semantic, source, owner in bindings:
        reference = (owner_key(owner), source)
        # T-SEC-01: the manifest contains names, not the mapping from a
        # semantic alias to a source column's values. Equality plus presence is
        # the only identity mapping it can currently prove. In particular,
        # never map sales.region to an output named `region` when the compiler
        # says that security rule belongs to a different semantic alias.
        if not semantic or semantic != source or source not in materialised:
            return None
        previous_output = output_map.get(reference)
        if previous_output is not None and previous_output != source:
            return None
        output_map[reference] = source
    return output_map or None


def _pocket_is_rls_safe(pocket, compiled: CompiledPredicate) -> bool:
    """True iff a pocket may be served under active row-security without ever
    returning a row the principal's RLS forbids, and without a fail-closed 502.

    Bug-8018 (regression/residual of Bug-7033): the previous behaviour left
    pockets CATEGORICALLY unserved under RLS. A pocket may be served ONLY when we
    can PROVE:
      (1) ``security_dimension_columns`` is non-empty and no ``user_mapping`` rule
          is active (mapping subquery targets the source connection);
      (2) the defining SQL is a row-preserving ``SELECT * FROM <table> [WHERE]``
          (``_pocket_projects_all_columns``) — so the matcher's ``query ⊆ pocket``
          containment holds and no column/row is dropped; AND
      (3) each security binding has identical semantic and physical names, and
          that exact name is a materialised output in the pocket's
          ``row_manifest`` (``_pocket_materialised_columns``). The manifest
          records output names, not lineage; an alias-to-source mapping cannot
          be inferred from its presence (EVID-SEC-01).
    When all hold, the pocket table physically exposes each security column
    under the same identity name as the source, so the remapped compiled
    predicate narrows the pocket exactly as the source
    (``pocket ∩ query_filters ∩ rls == source ∩ query_filters ∩ rls`` because a
    pocket only serves when ``query ⊆ pocket``). Rows are only removed.

    Fail closed on EVERY condition we cannot prove (mirrors
    ``_aggregate_is_rls_safe``). A ``False`` never serves an unsafe pocket; it
    only makes the pocket look unavailable so routing falls back to the RLS-safe
    aggregate / source paths, which are already fail-closed.

    THIS GATE IS LIVE (Bug-8458 corrects the note that used to stand here). The
    producer landed: ``shared/pocket/row_manifest.write_pocket_row_manifest``
    writes ``row_manifest.columns`` on EVERY completed pocket refresh, so this
    function admits real pockets today and is the decision point for whether a
    pocket may be scanned under active row-level security. It is also re-run
    against a FRESH read of the pocket row at execution time by
    ``routing/pocket_generation_guard.assert_pocket_route_admissible``. Treat it
    as security-load-bearing code, not as a dormant placeholder: the earlier note
    said the producer was "out of this lane's scope" and that the gate
    "correctly falls back to source for every pocket", which a reader could take
    as licence to remove or weaken it.
    """
    # A row-manifest entry is an output name, not proof that a physical source
    # spelling has the same meaning. Prove and retain the compiler's semantic
    # binding once; admission, predicate remapping, and generation reproof all
    # use this exact helper. The generation guard calls _pocket_is_rls_safe on
    # its fresh row before scanning.
    return _pocket_security_output_map(pocket, compiled) is not None


async def _route_with_row_security(
    bound_query: BoundQuery,
    db: AsyncSession,
    compiled: CompiledPredicate,
    *,
    target_dialect: str | None = None,
    force_route: str | None = None,
    persona: Persona | None = None,
    source_update_probe: bool = False,
) -> RouteDecision:
    """Route with active row-security, attempting RLS-safe fast paths first.

    Bug-7033 fix: the old implementation unconditionally bypassed aggregate
    and pocket matching when RLS was active, on the (over-broad) premise that
    aggregates/pockets were built without knowing the audience. Now:

    * A pocket is "RLS-safe" when it is a PROVEN bare ``SELECT *`` subset of the
      model and its manifest proves identity-named security columns. Because
      the manifest lists outputs rather than lineage, semantic aliases are
      refused. The proven identity-bound predicate is injected per-scan into
      the pocket-rewritten SQL, narrowing it exactly as on the source. Pockets are
      attempted after the aggregates (Lane 6, owner decision D2). This
      is Bug-8018: previously pockets were categorically unserved under RLS.
    * An aggregate is "RLS-safe" when every security dimension column in the
      compiled predicate appears in the aggregate's grain. The predicate is
      injected into the SELECT that reads from the aggregate table, so the
      result is narrowed exactly as it would be on the source scan.
    * A pocket/aggregate we cannot PROVE safe is never served — the query falls
      back to the source route with the predicate injected (unchanged behavior).
      No forbidden row is ever returned: injection only removes rows, and the
      per-scan injector fails closed (DB "column does not exist") rather than
      running unfiltered if a security column is somehow absent.

    The security predicate is injected into the WHERE clause of **every**
    SELECT that scans a physical table (F-007-01), so UNION branches,
    scalar subqueries, subquery-first FROMs and CTE bodies are all
    constrained, and the predicate always applies before any LIMIT
    (Bug-915). Shapes that cannot be safely constrained are rejected
    with 403 — never executed unfiltered.

    When ``force_route="raw"``, dispatches to ``rewrite_for_raw`` instead
    of ``rewrite_for_source`` so the ungrouped flat-row query is produced,
    then the security predicate is still injected.
    """
    from src.rewrite.fact_grain_sql import selected_group_requires_exact_grain

    rules_list = ", ".join(compiled.active_rule_ids)
    security_rules_meta = list(compiled.applied_rules) if compiled.applied_rules else None

    # ---- RLS-safe pocket gates (Bug-8018) -------------------------------
    # Bug-7033 left pockets categorically unserved under RLS. A pocket is a
    # row-preserving subset of the model. ``_pocket_is_rls_safe`` serves it ONLY
    # when it is a proven row-preserving ``SELECT *`` AND its OWN row_manifest
    # proves every identity-named security column was materialised (not inferred
    # from the model shape); semantic aliases without output lineage are refused.
    # The same compiled predicate used by the source route is then valid on the
    # pocket. Pockets are attempted after aggregates, as in route_query and
    # architecture_query-routing.md.
    #
    # STRUCTURAL SOURCE-ONLY GATES (Bug-8018 review finding [2]): the same
    # verdict ``route_query`` applies before ANY pocket/aggregate match. A
    # disabled model, disabled aggregations, or a query over invalid objects
    # MUST go to source — a pocket would serve the base measure (wrong numbers
    # for a variant) or a structurally wrong shape. The verdict also gives this
    # branch the same forced-route refusal, route reason and Model Health alert.
    structural = _structural_source_gate(bound_query)
    if structural is not None:
        _reject_incompatible_force(force_route, structural.why)
        if bound_query.uses_invalid_objects and not source_update_probe:
            await _record_query_fallback_alert(bound_query, db)
    _pkt_skip_reason: str | None = None
    pkt_refusal_reason: str | None = None
    _structurally_source_only = (
        # Predicate-only preclusions (Bug-8018 review [3]): a deny-all principal
        # (no security columns) or a user_mapping rule can NEVER yield an RLS-safe
        # pocket, so skip the DB-hitting pocket match entirely on every such query.
        not compiled.security_dimension_columns
        or bool(compiled.mapping_source_ids)
        or force_route in ("source", "raw", "aggregate")
        or structural is not None
    )

    # ---- Attempt aggregate matching (Bug-7033) --------------------------
    # Skip aggregate matching when:
    #   - force_route is "source" or "raw" (caller explicitly wants source)
    #   - force_route is "pocket" (the RLS-safe pocket attempt below owns that
    #     route; if it did not serve, the forced pocket raises)
    #   - the model/query is structurally incompatible (same gates as the
    #     non-RLS path: disabled model, disabled aggregations, invalid objects,
    #     no grain for raw-flag)
    #
    # A skipped match that can reach a counted miss records its code, as the
    # same gates do without row security. ``force_route=source`` is never
    # counted and invalid objects are never written as a miss.
    _skip_agg = force_route in ("source", "raw", "pocket")
    _skip_agg_code: str | None = (
        AggregateSkipReason.ROW_SECURITY_RAW_ROUTE if force_route == "raw" else None
    )
    if not _skip_agg and structural is not None:
        _skip_agg = True
        _skip_agg_code = structural.skip_code

    agg_result = None
    agg_refusal_reason: str | None = None
    agg_skip_reasons: list[str] | None = (
        [_skip_agg_code] if _skip_agg_code is not None else None
    )
    metadata_failed = False
    if not _skip_agg:
        # The code of the late refusal of the matcher's chosen candidate,
        # recorded with the other candidates' codes (see the non-RLS path).
        late_skip_reason: str | None = None
        agg_query, agg_result = await _match_aggregate(
            bound_query,
            db,
            admissibility=lambda candidate: _aggregate_is_rls_safe(candidate, compiled),
            **({"source_update_probe": True} if source_update_probe else {}),
        )
        aggregate = agg_result.aggregate
        rejected = getattr(agg_result, "admissibility_rejected", None)
        if AggregateSkipReason.METADATA_UNAVAILABLE in (agg_result.skip_reasons or ()):
            agg_refusal_reason = AGGREGATE_METADATA_UNAVAILABLE_REASON
        if aggregate is None:
            if AggregateSkipReason.PERIOD_VARIANT_UNPROVEN in (agg_result.skip_reasons or ()):
                agg_refusal_reason = "The source calculates time comparisons over the governed model"
            if rejected is not None:
                _, rejected_reason = _rls_security_col_physical_map_with_reason(rejected, compiled)
                agg_refusal_reason = f"Aggregate {rejected.id} is not RLS-safe: {rejected_reason}"
                late_skip_reason = AggregateSkipReason.NOT_RLS_SAFE
        _agg_security_map, _agg_safety_reason = (
            _rls_security_col_physical_map_with_reason(aggregate, compiled)
            if aggregate is not None else ({}, None)
        )
        if aggregate is not None and _agg_security_map:
            _agg_name_to_canonical = getattr(agg_result, "name_to_canonical", None)
            _agg_logical_to_grain = getattr(agg_result, "logical_to_aggregate_grain", None)
            _agg_calc_expandable_rls = getattr(agg_result, "calc_expandable_measures", None)
            valid, _reason = validate_aggregate_route(
                agg_query,
                aggregate,
                name_to_canonical=_agg_name_to_canonical,
                logical_to_aggregate_grain=_agg_logical_to_grain,
            )
            if valid:
                agg_dialect, source_dialect, parity_reason, late_skip_reason = await _check_aggregate_connection(
                    agg_query, aggregate, db, target_dialect, security=compiled,
                )
                if parity_reason:
                    agg_refusal_reason = f"Aggregate {aggregate.id} {parity_reason}"
                if agg_refusal_reason is None:
                    try:
                        rewritten = rewrite_for_aggregate(
                            agg_query,
                            aggregate,
                            agg_dialect,
                            logical_to_aggregate_grain=_agg_logical_to_grain,
                            calc_expandable_measures=_agg_calc_expandable_rls,
                            source_dialect=source_dialect,
                        )
                    except AggregateRewriteUnsupported:
                        agg_refusal_reason = f"Aggregate {aggregate.id} cannot serve query shape"
                        late_skip_reason = AggregateSkipReason.REWRITE_UNSUPPORTED
                    else:
                        # Admission and injection use the same owner-qualified
                        # source-reference map. Never reconstruct an owner from
                        # a physical column spelling after grants are combined.
                        try:
                            _injection_compiled = _remap_security_columns(
                                compiled, _rls_security_col_physical_map(aggregate, compiled),
                            )
                        except RowSecurityCompileError:
                            _injection_compiled = None
                        if _injection_compiled is not None:
                            final_sql = _inject_security_where(
                                rewritten, _injection_compiled,
                                dialect=agg_dialect or "postgres",
                                force_route=force_route,
                            )
                            return RouteDecision(
                                route_type="aggregate",
                                rewritten_query=final_sql,
                                reason=(
                                    f"Row security active ({len(compiled.active_rule_ids)} "
                                    f"rule(s): {rules_list}); RLS-safe aggregate "
                                    f"{aggregate.id} served with predicate injection"
                                ),
                                aggregate_id=str(aggregate.id),
                                pocket_id=None,
                                pocket_skipped_reason=_pkt_skip_reason,
                                security_rules_applied=security_rules_meta,
                                target_dialect=agg_dialect,
                                source_dialect=target_dialect,
                                pending_hit_credit=aggregate,
                                required_grain=getattr(agg_result, "required_grain", None),
                                requires_exact_grain=getattr(agg_result, "requires_exact_grain", None),
                                grouped_grain=getattr(agg_result, "grouped_grain", None),
                                required_statistics=getattr(agg_result, "required_statistics", None),
                                security_compiled=compiled,
                                # Bug-8457: bind to the admitted generation.
                                admitted_generation=aggregate_generation_of(
                                    aggregate
                                ),
                                admission_skipped_reasons=list(
                                    getattr(agg_result, "skip_reasons", None) or []
                                ),
                                admission_filter_columns_missing=list(
                                    getattr(agg_result, "filter_columns_missing", None) or []
                                ),
                            )
                        else:
                            agg_refusal_reason = f"Aggregate {aggregate.id} security columns could not be remapped"
                            late_skip_reason = AggregateSkipReason.NOT_RLS_SAFE
            else:
                # Fixed text: the validator's detail can name a security
                # column's value. The code records what refused it.
                agg_refusal_reason = (
                    f"Aggregate {aggregate.id} rejected by the exactness check "
                    "(grain or filter column)"
                )
                late_skip_reason = AggregateSkipReason.EXACTNESS_REJECTED
        elif aggregate is not None:
            agg_refusal_reason = f"Aggregate {aggregate.id} is not RLS-safe: {_agg_safety_reason}"
            late_skip_reason = AggregateSkipReason.NOT_RLS_SAFE
        agg_skip_reasons = _miss_skip_reasons(
            getattr(agg_result, "skip_reasons", None), late_skip_reason,
        )

        # Bug-7601: apply miss-decay in the RLS path too.  If the matcher
        # found an aggregate but the RLS path did not serve it (unsafe,
        # validation failed, rewrite failed, or rename failed), the
        # aggregate's hit-rate should decay so eviction ranking stays fair
        # for RLS-heavy workloads.
        metadata_failed = AggregateSkipReason.METADATA_UNAVAILABLE in (agg_skip_reasons or ())
        if (
            not source_update_probe and not metadata_failed
            and (aggregate is not None or rejected is not None)
        ):
            await record_aggregate_miss(aggregate or rejected, db)

    # ---- force_route guard (after aggregate attempt) --------------------
    # If the caller forced aggregate/pocket and no safe candidate matched,
    # raise rather than silently returning source.
    # Lane 6 (owner decision D2): under row security as well, pockets are the
    # next candidate after the aggregates (coarsest sufficient first).
    if not _structurally_source_only and not metadata_failed:
        _pkt_result = await find_best_pocket(
            bound_query, db,
            persona_id=str(persona.id) if persona is not None else None,
            row_security=compiled,
            **({"source_update_probe": True} if source_update_probe else {}),
        )
        _pkt = _pkt_result.pocket
        _pkt_skip_reason = _pkt_result.skipped_reason
        if _pkt is not None:
            # Prove the pocket physically contains every security column (via its
            # own row_manifest) before serving it (finding [A]/[1]).
            from src.routing.cross_connection_parity import parity_refusal

            _pkt_rls_safe = _pocket_is_rls_safe(_pkt, compiled)
            _pkt_parity_reason = await parity_refusal(
                bound_query, _pkt, db, artifact_kind="pocket",
                security=compiled,
            ) if _pkt_rls_safe else None
            if _pkt_rls_safe and not _pkt_parity_reason:
                _pkt_dialect = (
                    await _resolve_aggregate_target_dialect(_pkt, db) or target_dialect
                )
                try:
                    _pkt_rewritten = rewrite_for_pocket(bound_query, _pkt, _pkt_dialect)
                except PocketRewriteUnsupported:
                    # An unsafe rewrite (Bug-6976) means the pocket did NOT
                    # serve; fall through to the source path rather than
                    # injecting the predicate into the unrewritten source SQL.
                    _pkt_rewritten = None
                    _pkt_skip_reason = PocketSkipReason.REWRITE_UNSAFE
                if _pkt_rewritten is not None:
                    # Re-derive the identity output mapping for the actual
                    # pocket that will be scanned, then constrain by the
                    # proved materialized column.
                    # Keep the original compiled predicate on the decision for
                    # the source fallback if this pocket disappears.
                    _security_output_map = _pocket_security_output_map(_pkt, compiled)
                    if _security_output_map is None:
                        # The same proof is used at admission above; retain a
                        # fail-closed guard if local state changed unexpectedly.
                        _pkt_skip_reason = PocketSkipReason.NOT_RLS_SAFE
                    else:
                        try:
                            _security_injection_compiled = _remap_security_columns(
                                compiled, _security_output_map,
                            )
                        except RowSecurityCompileError:
                            _pkt_skip_reason = PocketSkipReason.NOT_RLS_SAFE
                        else:
                            _pkt_final_sql = _inject_security_where(
                                _pkt_rewritten, _security_injection_compiled,
                                dialect=_pkt_dialect or "postgres",
                                force_route=force_route,
                            )
                            return RouteDecision(
                                route_type="pocket",
                                rewritten_query=_pkt_final_sql,
                                reason=(
                                    f"Row security active ({len(compiled.active_rule_ids)} "
                                    f"rule(s): {rules_list}); RLS-safe pocket {_pkt.id} "
                                    f"served with predicate injection"
                                ),
                                aggregate_id=None,
                                pocket_id=str(_pkt.id),
                                security_rules_applied=security_rules_meta,
                                target_dialect=_pkt_dialect,
                                source_dialect=target_dialect,
                                # MANDATORY: carry the compiled predicate so the
                                # routed-cache-table-missing fallback (routes.py)
                                # re-injects it into the source SQL. Without this a
                                # missing pocket table would fall back to UNFILTERED
                                # source — a data leak.
                                security_compiled=compiled,
                                # Bug-8455: bind to the admitted generation.
                                admitted_generation=pocket_generation_of(_pkt),
                                admission_skipped_reasons=list(agg_skip_reasons or []),
                                admission_filter_columns_missing=list(
                                    getattr(agg_result, "filter_columns_missing", None) or []
                                ),
                            )
            else:
                # A pocket matched but is not provably RLS-safe (hidden security
                # column, user_mapping rule, or non-bare-star). Surface WHY so
                # route diagnostics can explain the miss (finding [4]).
                _pkt_skip_reason = PocketSkipReason.NOT_RLS_SAFE
                pkt_refusal_reason = (
                    f"Pocket {_pkt.id} {_pkt_parity_reason}" if _pkt_rls_safe
                    else f"Pocket {_pkt.id} is not RLS-safe"
                )

    if force_route == "aggregate":
        refusal_note = f" {agg_refusal_reason}." if agg_refusal_reason else ""
        raise NoAggregateMatchError(
            "force_route='aggregate' but no RLS-safe aggregate matched "
            f"for this query under the active row-security rules.{refusal_note} "
            "Remove force_route to run the query against the source."
        )
    if force_route == "pocket":
        _pkt_reason = f" (pocket skip reason: {_pkt_skip_reason})" if _pkt_skip_reason else ""
        refusal_note = f" {pkt_refusal_reason}." if pkt_refusal_reason else ""
        raise NoAggregateMatchError(
            "force_route='pocket' but no RLS-safe pocket matched under the "
            "active row-level security rules (a pocket is RLS-safe only when it "
            "is a provable row-preserving SELECT * whose materialised columns "
            f"cover every security column){_pkt_reason}.{refusal_note} Remove force_route to "
            "run the query against the source."
        )

    # ---- Source / raw fallback -------------------------------------------
    # Bug-7029: a force_route="raw" request whose shape the raw builder cannot
    # render (unresolvable WHERE, or a complex shape such as a UNION) is
    # downgraded to the source route so the security predicate can still be
    # injected per-scan. Both routes are fail-closed (the predicate constrains
    # EVERY physical scan, including each UNION branch), so no rows leak — but
    # the downgrade must NOT be silent: it is surfaced in ``reason`` below so
    # the caller can see the forced route was not honoured (and why), rather
    # than assuming a raw route was served.
    _raw_requested = force_route == "raw"
    _raw_ok = _raw_requested and not selected_group_requires_exact_grain(bound_query) and not (
        getattr(bound_query.logical_query, "has_unresolvable_where", False)
        or getattr(bound_query.logical_query, "has_complex_sql", False)
    )
    _raw_downgrade_reason: str | None = None
    if _raw_ok:
        try:
            # Bug-9914: hand the raw rewriter the same compiled owner metadata
            # the source rewriter gets, so a security column owned by a joined
            # dimension is kept in the raw plan and the predicate binds to it.
            rewritten = await rewrite_for_raw(
                bound_query,
                db,
                target_dialect=target_dialect,
                security_column_owners=compiled.security_column_owners,
            )
            route_type = "raw"
        except RawRouteUnsupported as _raw_exc:
            # An ungrouped detail-row query was admitted only for the raw
            # route; without it the refusal stands, as without row security.
            _ungrouped = _ungrouped_select_dimensions(bound_query)
            if _ungrouped:
                raise _ungrouped_refusal(_ungrouped) from _raw_exc
            # Bug-5880: same fallback as the non-RLS raw branch — the source
            # rewrite preserves predicates the raw builder cannot render.
            rewritten = await _secured_source_rewrite(
                bound_query, db, target_dialect=target_dialect, compiled=compiled,
            )
            route_type = "source"
            _raw_downgrade_reason = str(_raw_exc)
    else:
        rewritten = await _secured_source_rewrite(
            bound_query, db, target_dialect=target_dialect, compiled=compiled,
        )
        route_type = "source"
        if _raw_requested:
            # Bug-7029: raw was forced but the shape (unresolvable WHERE / UNION
            # / other complex SQL) is not raw-servable; record why for the reason.
            _raw_downgrade_reason = (
                "WHERE clause not fully representable as semantic filters"
                if getattr(bound_query.logical_query, "has_unresolvable_where", False)
                else "complex SQL shape (e.g. UNION/subquery/CTE) not raw-servable"
            )

    final_sql = _inject_security_where(
        rewritten, compiled, dialect=target_dialect or "postgres",
        force_route=force_route,
    )

    agg_note = (agg_refusal_reason or "no RLS-safe aggregate matched") if not _skip_agg else "aggregate matching skipped"
    pkt_note = (pkt_refusal_reason or "no RLS-safe pocket matched") if not _structurally_source_only else "pocket matching skipped"
    matcher_note = f"{agg_note}; {pkt_note}"
    if structural is not None:
        # Name the structural reason, as the unsecured branch does. Appended so
        # the skipped-matcher wording that miss classification reads is kept.
        matcher_note = f"{matcher_note}; {structural.reason}"
    # Bug-7029: surface a forced-raw → source downgrade explicitly so it is not
    # silent. The query still runs correctly (predicate injected per-scan).
    _route_note = f"{route_type} route with predicate injection"
    if _raw_downgrade_reason is not None:
        _route_note = (
            "force_route=raw downgraded to source route with predicate "
            f"injection ({_raw_downgrade_reason})"
        )
    return RouteDecision(
        route_type=route_type,
        rewritten_query=final_sql,
        reason=(
            f"Row security active ({len(compiled.active_rule_ids)} rule(s): "
            f"{rules_list}); {matcher_note}; {_route_note}"
        ),
        aggregate_id=None,
        pocket_id=None,
        pocket_skipped_reason=_pkt_skip_reason,
        security_rules_applied=security_rules_meta,
        target_dialect=target_dialect,
        security_compiled=compiled,
        log_miss=force_route != "source",
        aggregate_skipped_reasons=agg_skip_reasons,
        required_grain=getattr(agg_result, "required_grain", None),
        requires_exact_grain=getattr(agg_result, "requires_exact_grain", None),
        grouped_grain=getattr(agg_result, "grouped_grain", None),
        required_statistics=getattr(agg_result, "required_statistics", None),
        filter_columns_missing=list(
            getattr(agg_result, "filter_columns_missing", None) or []
        ),
    )


# Bug-8809. The CLOSED vocabulary of reasons this rejection can carry to a
# caller. Every member is a fixed token authored here — never a value derived
# from the query, the model or an exception message — which is what makes the
# 403 body safe for the lowest-trust caller by construction instead of by a
# sanitising pass that has to out-guess free prose.
ROW_SECURITY_REJECT_REASON_CODES: frozenset[str] = frozenset({
    # Emitted only when a call site passes a token that is not registered here
    # (see the fail-closed branch below) — never chosen deliberately.
    "unsupported_shape",
    "sql_unparseable",
    "predicate_dialect_unsupported",
    "predicate_unparseable",
    "scope_analysis_failed",
    "table_reference_unresolved",
    "table_outside_select_scope",
    "no_table_scan",
    # Bug-8896/9264: a security column's owning relation is not scanned in a
    # SELECT the predicate must constrain, so it cannot be bound to a proven
    # scan. Generic token — carries no column/table identifier.
    "security_column_owner_not_scanned",
})


async def _secured_source_rewrite(bound_query, db, *, target_dialect, compiled):
    """Source rewrite under row security. A security owner the plan can join
    only by multiplying rows is not scanned, so the query gets the row-security
    refusal (403), not a binding error (owner, 15 Dec 2026). No force_route
    hint: the source route refuses it too."""
    from src.rewrite.fact_grain_sql import selected_group_requires_exact_grain

    try:
        return await rewrite_for_source(
            bound_query,
            db,
            target_dialect=target_dialect,
            security_column_owners=compiled.security_column_owners,
            allow_fanout=selected_group_requires_exact_grain(bound_query),
        )
    except SecurityOwnerMultipliesRows as exc:
        _reject_row_security_shape("security_column_owner_not_scanned", diagnostic=str(exc))


def _reject_row_security_shape(
    reason_code: str,
    *,
    diagnostic: str = "",
    force_route: str | None = None,
):
    """Fail closed: refuse to run a query whose shape cannot be safely
    constrained by the row-security predicate (F-007-01).

    Bug-7029: when ``force_route`` pinned a fast path (raw/aggregate/pocket),
    add a hint that removing the pin may let the query run — the pinned route
    can narrow the set of shapes the security injector accepts, so the generic
    "rewrite as a plain SELECT" advice is unhelpful when the user's SQL is
    already a plain SELECT and only the forced route made it unservable.

    Bug-8809 [SECURITY]: this used to take a free-prose ``reason`` and
    interpolate it into the caller-visible ``message``. Two of the seven call
    sites fed it real identifiers — the ``RowSecurityDialectError`` text, which
    ``predicate_compiler`` builds out of the model's security-dimension COLUMN
    NAMES, and the two scan-resolution branches, which name the physical TABLE.
    Nothing downstream could take it back: an ``HTTPException`` bypasses every
    response-model sanitiser in ``api/_sql_disclosure.py``, and embed sessions
    (anonymous, link-shareable, and specifically designed to carry an RLS
    subject) reach this branch on all four row-returning routes. So a 403 that
    exists to protect row-level data was itself disclosing the schema the row
    security is written over.

    The channel is now closed rather than filtered. Callers pass a token from
    ``ROW_SECURITY_REJECT_REASON_CODES`` — which a client can localise — plus
    an optional ``diagnostic`` that goes to the SERVICE LOG only. The
    ``force_route`` hint stays in the body because it is the caller's own
    submitted value echoed back, not something it learns from us.
    """
    from fastapi import HTTPException

    if reason_code not in ROW_SECURITY_REJECT_REASON_CODES:
        # Fail closed on the guard itself: an unknown token means a call site
        # was added without registering its reason, and the safe response is to
        # publish nothing about it rather than to pass it through.
        logger.error(
            "unregistered row-security reject reason_code %r; "
            "publishing the generic code instead", reason_code,
        )
        reason_code = "unsupported_shape"

    logger.warning(
        "row-security injection rejected the query shape "
        "(reason_code=%s force_route=%s): %s",
        reason_code, force_route, diagnostic or "-",
    )

    message = (
        "This query cannot be safely constrained by the active "
        "row-level security rules. Rewrite it as a plain SELECT "
        "(or a UNION of plain SELECTs) over the model."
    )
    if force_route:
        message += (
            f" This request pinned force_route={force_route!r}; removing "
            "force_route (or using force_route='source') may allow it to run "
            "under the active row-security rules."
        )
    raise HTTPException(
        status_code=403,
        detail={
            "error_code": "row_security_unsupported_shape",
            "reason_code": reason_code,
            "message": message,
        },
    )


def _remap_security_columns(compiled, mapping: dict[tuple[tuple[str, ...], str], str]):
    """Map each bound reference once for a proven materialized result scan.

    The source owner is part of the input identity, including when different
    owners use one physical spelling. Mapping-subquery columns stay internal.
    The returned predicate remains in its original compile dialect.
    """
    import copy
    import dataclasses
    import sqlglot
    from sqlglot import exp
    from shared.security.predicate_compiler import _resolve_sqlglot_dialect

    dialect = _resolve_sqlglot_dialect(compiled.compile_connector)
    if dialect is None:
        raise RowSecurityCompileError("row-security compile dialect is unknown")
    try:
        ast = sqlglot.parse_one(
            f"SELECT 1 WHERE {render_predicate_for_dialect(compiled, dialect)}", read=dialect,
        )
        predicate = ast.args["where"].this
        for column in list(predicate.find_all(exp.Column)):
            if column.find_ancestor(exp.Subquery) is not None:
                continue
            physical = mapping[(column_owner_key(column), column.name)]
            column.replace(exp.column(physical, quoted=True))
    except Exception as exc:
        raise RowSecurityCompileError("row-security reference cannot map to the materialized result") from exc
    updates = dict(
        sql_expression=predicate.sql(dialect=dialect),
        security_dimension_columns=tuple(dict.fromkeys(mapping.values())),
        security_column_owners=(), security_dimension_bindings=(),
        security_dimension_column_ids=(),
    )
    if dataclasses.is_dataclass(compiled):
        return dataclasses.replace(compiled, **updates)
    clone = copy.copy(compiled)
    for key, value in updates.items():
        setattr(clone, key, value)
    return clone


def _without_security_owners(compiled):
    """Return an injection copy for a proven single materialized scan.

    This identity-only helper remains for callers/tests that need to suppress
    source-owner qualification after proving the scanned relation. Pocket RLS
    admission uses ``_pocket_security_output_map`` instead, since it must also
    prove semantic-to-output identity before any remapping.
    """
    bindings = getattr(compiled, "security_dimension_bindings", ()) or ()
    if len({owner for _, _, owner in bindings if owner}) > 1:
        raise RowSecurityCompileError(
            "a single materialized scan cannot prove multiple source owners"
        )
    mapping = {(owner_key(owner), physical): physical for _, physical, owner in bindings}
    if not bindings:
        mapping = {((), column): column for column in compiled.security_dimension_columns}
    return _remap_security_columns(compiled, mapping)


def _inject_security_where(
    sql: str, compiled: CompiledPredicate, dialect: str = "postgres",
    *, force_route: str | None = None,
) -> str:
    """Inject the security predicate into every SELECT that scans a table.

    F-007-01 fix — design: **per-scan injection, fail closed.** The old
    implementation ANDed the predicate into the *first* WHERE found
    depth-first, which mis-scoped or skipped filtering on UNION, scalar
    subquery and subquery-first FROM shapes. Now:

    * Every ``exp.Table`` scan that is not a CTE reference is resolved to
      its nearest enclosing SELECT, and each such SELECT gets the
      predicate ANDed into its own WHERE (created when absent). Every
      physical scan lives in exactly one nearest enclosing SELECT, so no
      branch of any set operation, subquery or CTE escapes the filter.
    * Injecting inside the same SELECT as the scan keeps the predicate
      ahead of LIMIT (Bug-915 stays fixed: ``LIMIT N`` returns up to N
      *allowed* rows).
    * Predicates are column-name scoped by design (same semantics the
      original subquery wrap had): scopes where the security column is
      not visible fail in the database ("column does not exist") rather
      than running unfiltered, and over-filtering a non-protected table
      that shares the column name can only narrow, never widen, results.
    * Parse failures, scans outside any SELECT, or zero injection sites
      reject with 403 (no silent subquery-wrap fallback — the wrap
      re-broke LIMIT semantics and could not fix scalar-subquery leaks).

    F-007-03 fix (in passing): parse and render use the *target* dialect
    instead of hard-coded postgres, so injection actually runs for
    non-PostgreSQL targets instead of silently falling back to the wrap.

    Bug-1070 fix: the predicate is combined with an existing WHERE via
    sqlglot's precedence-aware ``exp.and_`` (which parenthesizes operand
    connectors) instead of a raw ``exp.And`` node. A raw AND around a
    top-level ``OR`` WHERE rendered as ``A OR B AND pred``, which the
    database parses as ``A OR (B AND pred)`` — every row matching ``A``
    bypassed the security filter.

    Bug-1071 fix: scan-vs-CTE discrimination is alias-scope-aware via
    sqlglot scope analysis instead of bare-name matching against the
    statement-wide CTE alias set. Bare-name matching wrongly excluded a
    *physical* scan whose unqualified name collides with a CTE alias
    (e.g. the scan inside ``WITH sales AS (SELECT … FROM sales)``).
    Any table reference scope analysis cannot account for is rejected
    with 403 — never executed unfiltered.
    """
    import sqlglot
    from sqlglot import exp
    from sqlglot.optimizer.scope import Scope, traverse_scope

    try:
        ast = sqlglot.parse_one(sql, read=dialect)
    except Exception:
        _reject_row_security_shape(
            "sql_unparseable",
            diagnostic="the SQL could not be parsed for predicate injection",
            force_route=force_route,
        )

    # Bug-8396 (RLS bypass): ``compiled.sql_expression`` is quoted in the dialect
    # of the connector it was COMPILED for (the model's SOURCE), but ``dialect``
    # here is the dialect of whatever we are actually serving from — which for an
    # aggregate may be a target on a DIFFERENT connector. Parsing a
    # PostgreSQL-quoted predicate with ``read="bigquery"`` turns ``"region"``
    # into a STRING LITERAL, so ``NOT "region" = 'EMEA'`` becomes the
    # constant-true ``NOT 'region' = 'EMEA'`` and every row is served.
    # ``render_predicate_for_dialect`` performs the conversion once, in one
    # place, and PROVES the column set survived it. It raises rather than
    # guessing, and a raise here must reject (never run unfiltered).
    try:
        _predicate_sql = render_predicate_for_dialect(compiled, dialect)
    except Exception as _dialect_err:
        # Bug-8809: ``_dialect_err`` names the model's security-dimension
        # COLUMNS. It goes to the log via ``diagnostic``, never to the caller.
        _reject_row_security_shape(
            "predicate_dialect_unsupported",
            diagnostic=(
                "the security predicate could not be safely rendered for the "
                f"execution dialect ({_dialect_err})"
            ),
            force_route=force_route,
        )
    try:
        security_ast = sqlglot.parse_one(
            f"SELECT 1 WHERE {_predicate_sql}", read=dialect
        )
        security_where = security_ast.find(exp.Where)
    except Exception:
        security_where = None
    if security_where is None:
        _reject_row_security_shape(
            "predicate_unparseable",
            diagnostic="the security predicate could not be parsed",
            force_route=force_route,
        )
    predicate = security_where.this

    # Scope-resolve every table reference (Bug-1071). A reference whose
    # scope source is another Scope is a CTE / derived-table read — its
    # body is its own scope and is constrained there, so the reference
    # itself needs no (and may not support a) second filter. A reference
    # whose source is the physical ``exp.Table`` is a scan to constrain.
    try:
        scopes = traverse_scope(ast)
    except Exception:
        _reject_row_security_shape(
            "scope_analysis_failed",
            diagnostic="the SQL could not be scope-analysed for predicate injection",
            force_route=force_route,
        )

    # Collect injection targets BEFORE mutating the tree so the copies of
    # the predicate (which may contain its own subquery, e.g. user_mapping
    # rules) are never re-walked.
    #
    # ONE target per distinct SELECT — deliberately NOT one per physical scan.
    # See the "Bug-7034 rejected fix" note at the injection loop below: a
    # per-scan target list fans the predicate out onto every relation in the
    # join, including dimension relations that do not carry the security
    # column at all.
    targets: list[exp.Select] = []
    seen: set[int] = set()
    visited: set[int] = set()
    for scope in scopes:
        for table in scope.tables:
            visited.add(id(table))
            source = scope.sources.get(table.alias_or_name)
            if isinstance(source, Scope):
                continue  # CTE / derived-table reference, not a scan
            if not isinstance(source, exp.Table):
                # Bug-8809: ``table.name`` is a PHYSICAL table name — log it,
                # do not publish it.
                _reject_row_security_shape(
                    "table_reference_unresolved",
                    diagnostic=(
                        f"table reference {table.name!r} could not be resolved "
                        "to a physical scan"
                    ),
                    force_route=force_route,
                )
            select = table.find_ancestor(exp.Select)
            if select is None:
                _reject_row_security_shape(
                    "table_outside_select_scope",
                    diagnostic=(
                        f"table {table.name!r} is scanned outside any SELECT scope"
                    ),
                    force_route=force_route,
                )
            if id(select) not in seen:
                seen.add(id(select))
                targets.append(select)

    # Fail-closed sweep: any table node scope analysis did not visit
    # (INSERT/CTAS targets, non-SELECT statements, exotic positions) must
    # reject rather than run unfiltered.
    for table in ast.find_all(exp.Table):
        if id(table) not in visited:
            _reject_row_security_shape(
                "table_outside_select_scope",
                diagnostic=(
                    f"table {table.name!r} is scanned outside any SELECT scope"
                ),
                force_route=force_route,
            )

    if not targets:
        _reject_row_security_shape(
            "no_table_scan",
            diagnostic="no table scan found to constrain",
            force_route=force_route,
        )

    # Bug-7034 (REJECTED FIX — read before "fixing" the ambiguity again).
    #
    # Bug-7034 reports a real defect: when TWO joined relations both expose the
    # security column (e.g. a self-join, or a fact and a dimension that both
    # carry ``region_code``), the bare predicate ``region_code = 'NORTH'`` is
    # ambiguous and the database rejects the query.
    #
    # The obvious fix — make ``targets`` one entry per PHYSICAL SCAN and
    # alias-qualify the predicate with each scan's alias — is WRONG and must
    # not be reinstated. ``scope.tables`` enumerates EVERY relation in the
    # query, not the relations that carry the security column, and nothing in
    # ``CompiledPredicate`` says which relation owns it. Fanning the predicate
    # out therefore emits, for the ordinary star-schema shape
    #     FROM sales f JOIN dim_product d ON f.product_id = d.id
    # the clause ``f."region_code" = 'NORTH' AND d."region_code" = 'NORTH'``.
    # ``dim_product`` has no ``region_code``, so EVERY row-security-protected
    # query over a joined model fails at the source. Where a second relation
    # does happen to carry the column, ANDing a second copy silently
    # over-filters and under-reports. Measured on this code:
    #   main    -> WHERE "region_code" = 'NORTH'                    (1 clause)
    #   fan-out -> WHERE f."region_code" = ... AND d."region_code" = ...
    # A correct fix must PROVE which relation owns the column (the model knows;
    # this function does not) and qualify only that one. See the intake filed
    # for Bug-7034 and the guard in
    # ``tests/test_bug_7034_rls_injection_must_not_fan_out.py``.
    #
    # F-007-05 / Bug-8896 / Bug-9373: when ``CompiledPredicate.security_column_
    # owners`` names the owning physical table(s), emit one predicate copy per
    # SCAN (owner table, alias) in this SELECT, each copy binding every column
    # that owner carries to that one alias. That disambiguates a self-join (two
    # scans of one owner) and constrains a join of two distinct owners, without
    # ever fanning the predicate onto a relation the model does not name as an
    # owner and without ever evaluating one rule across two rows (F-R2-01).
    # Empty owners keep the historic bare column so a fact-only star still works.
    owners = tuple(getattr(compiled, "security_column_owners", ()) or ())

    def _predicate_columns(pred: exp.Expression):
        """The predicate's own columns, never those inside its subqueries.

        Bug-10324: a user-mapping rule compiles to ``col IN (SELECT value FROM
        map WHERE user = ...)``. Qualifying the subquery's ``value`` column with
        the owner alias when it shares the security column's name correlates the
        subquery to the outer row and makes the rule true for every row.
        """
        for col in pred.find_all(exp.Column):
            if col.find_ancestor(exp.Subquery) is None:
                yield col

    def _qualify_for_select(select_node: exp.Select, pred: exp.Expression) -> exp.Expression:
        qualified = pred.copy()
        if not owners:
            return qualified
        # F-007-05 / Bug-8896 / Bug-9264: bind the security column to the OWNING
        # relation. The prior cut recorded only the FIRST alias per physical
        # table, so a self-join of the owner (``FROM employees e1 JOIN employees
        # e2``) qualified only ``e1`` and left the ``e2`` scan row-UNSECURED.
        # Collect EVERY alias of each owner in this SELECT and constrain each one.
        aliases_by_table: dict[tuple[str, ...], list[exp.Identifier]] = {}
        qualifications_by_name: dict[str, set[tuple[str, ...]]] = {}
        for table in select_node.find_all(exp.Table):
            enclosing = table.find_ancestor(exp.Select)
            if enclosing is not select_node:
                continue
            identity = tuple(part.name if part.args.get("quoted") else part.name.lower() for part in table.parts)
            if not identity:
                continue
            alias_clause = table.args.get("alias")
            alias = alias_clause.this if alias_clause is not None else table.this
            aliases = aliases_by_table.setdefault(identity, [])
            if alias not in aliases:
                aliases.append(alias)
            qualifications_by_name.setdefault(identity[-1], set()).add(identity)
        for name, identities in qualifications_by_name.items():
            if len(identities) == 1:
                aliases_by_table.setdefault((name,), aliases_by_table[next(iter(identities))])
            else:
                # A bare legacy hint cannot choose between different schemas.
                aliases_by_table.pop((name,), None)
        owners_for_col: dict[str, list[tuple[str, ...]]] = {}
        for owner in owners:
            col_name, physical = owner[:2]
            owners_for_col.setdefault((col_name or "").lower(), []).append(owner_key(physical))
        # Resolve each unqualified security column to EVERY owner relation
        # actually scanned in THIS select. ``owners`` is the model's proven
        # owner list: it is never fanned onto a relation that does not own the
        # column (Bug-7034), but every owning relation that IS scanned must be
        # constrained. Bug-9373: taking only the FIRST present candidate left
        # the second owner's scan row-UNSECURED, so ``FROM sales s JOIN
        # employees e`` (both carrying region_code) constrained ``s`` only and
        # a user selecting ``e.region_code`` saw every region.
        col_to_owners: dict[tuple[tuple[str, ...], str], list[tuple[str, ...]]] = {}
        referenced_tables: list[tuple[str, ...]] = []
        for col in _predicate_columns(qualified):
            reference = (column_owner_key(col), col.name)
            # Scoped references already carry the bound owner. Reconstructing
            # it from the bare column would change OR grants (Bug-12077).
            candidates = [column_owner_key(col)] if col.table else owners_for_col.get(col.name.lower())
            if not candidates:
                continue  # not a security column -> leave bare (historic path)
            present: list[tuple[str, ...]] = []
            for t in candidates:
                if t in aliases_by_table and t not in present:
                    present.append(t)
            if not present:
                # The model names this a security column but its owning relation
                # is not scanned in this SELECT, so we cannot prove which scan it
                # binds to. Leaving it bare could bind to an unrelated same-named
                # column (fail-open). Fail CLOSED instead (F-007-01).
                _reject_row_security_shape(
                    "security_column_owner_not_scanned",
                    diagnostic=(
                        "a row-security column could not be bound to the relation "
                        "that owns it in this query shape"
                    ),
                    force_route=force_route,
                )
            col_to_owners[reference] = present
            for t in present:
                if t not in referenced_tables:
                    referenced_tables.append(t)
        if not referenced_tables:
            # No security column resolved to a scanned owner -> historic bare
            # inject (a fact-only star with empty/unmatched owners still works).
            return qualified
        # A compiled predicate is a per-row condition on ONE relation row, so
        # one predicate copy exists to constrain ONE scan (owner T, alias a) and
        # binds EVERY security column T owns to that same alias. Columns T does
        # not own bind to their own owners' scans, one alias per owner within
        # the copy. Emit one copy per (owner, alias) scan and AND them:
        #   self-join (employees e1, e2; both columns owned by employees)
        #       -> P[e1] AND P[e2]
        #   two co-owners (sales s, employees e both own both columns)
        #       -> P[s] AND P[e]
        #   two owners, one column (Bug-9373)   -> P[s] AND P[e]
        #   mixed (region on s and e, dept on e) -> P(s.region, e.dept) AND
        #                                          P(e.region, e.dept)
        # F-R2-01 (1.1.7 review round 1): the previous cut ranged a product
        # over COLUMNS independently and so also emitted copies that bound
        # ``region_code`` to ``e1`` and ``dept`` to ``e2`` -- half a rule on
        # one row, half on another. For an OR-composed predicate (two named
        # role grants, F-007-03) those mixed copies excluded rows the pure
        # per-scan copies admit. Never mix two scans of one owner in a copy.
        import itertools

        col_names = list(col_to_owners)
        copies: list[tuple[tuple[tuple[tuple[str, ...], str], exp.Identifier], ...]] = []
        for anchor in referenced_tables:
            anchored = [c for c in col_names if anchor in col_to_owners[c]]
            others = [c for c in col_names if anchor not in col_to_owners[c]]
            for anchor_alias in aliases_by_table[anchor]:
                other_owner_choices = [col_to_owners[c] for c in others]
                for owner_combo in itertools.product(*other_owner_choices):
                    other_owners: list[tuple[str, ...]] = []
                    for t in owner_combo:
                        if t not in other_owners:
                            other_owners.append(t)
                    alias_choices = [aliases_by_table[t] for t in other_owners]
                    for alias_combo in itertools.product(*alias_choices):
                        alias_of_owner = dict(zip(other_owners, alias_combo))
                        alias_of_owner[anchor] = anchor_alias
                        owner_of_col = dict(zip(others, owner_combo))
                        for c in anchored:
                            owner_of_col[c] = anchor
                        mapping = tuple(
                            (c, alias_of_owner[owner_of_col[c]]) for c in col_names
                        )
                        if mapping not in copies:
                            copies.append(mapping)
        combined: exp.Expression | None = None
        for mapping in copies:
            alias_for_col = dict(mapping)
            one = pred.copy()
            for col in list(_predicate_columns(one)):
                alias = alias_for_col.get((column_owner_key(col), col.name))
                if alias is not None:
                    col.set("table", alias.copy())
                    col.set("db", None)
                    col.set("catalog", None)
            combined = one if combined is None else exp.and_(combined, one)
        return combined

    for select in targets:
        this_pred = _qualify_for_select(select, predicate)
        existing_where = select.args.get("where")
        if existing_where is not None:
            # exp.and_ parenthesizes connector operands, so a top-level
            # OR in the user's WHERE cannot absorb the predicate into
            # one branch (Bug-1070).
            combined = exp.and_(
                existing_where.this, this_pred, copy=False
            )
            existing_where.set("this", combined)
        else:
            select.set("where", exp.Where(this=this_pred))

    # RLS render-boundary (intake rls-inject-security-render-boundary-bypass):
    # route the final emission through the single dialect render boundary in
    # rewrite/dialects.py instead of a raw ``ast.sql(dialect=...)`` so any
    # pre-generation dialect guard added there (semi-additive fail-loud, T-SQL
    # bracket escaping, week numbering) fires uniformly on the RLS path too.
    # The input SQL is ALREADY the target-dialect-rendered query (the rewriter
    # rendered it), so it is NOT PG-canonical — pass ``pg_canonical=False`` so
    # the WEEK->ISOWEEK rewrite (which only fires on PG-canonical input) is not
    # re-applied to already-emitted target SQL.
    from src.rewrite.dialects import render_tree_for_dialect
    return render_tree_for_dialect(ast, dialect, pg_canonical=False)


async def _record_query_fallback_alert(
    bound_query: BoundQuery,
    db: AsyncSession,
) -> None:
    """Record one ``query_fallback`` alert per invalid object touched.

    Dedup is handled at the database layer, so repeated fallbacks for
    the same object just bump ``occurrence_count``. Wrapped in a
    broad try/except so alert-write failures never block a query.
    """
    try:
        from shared.semantic.model_alerts import (
            CATEGORY_QUERY_FALLBACK,
            OBJECT_DIMENSION,
            OBJECT_MEASURE,
            SEVERITY_WARNING,
            record_alert,
        )
    except Exception as import_exc:
        logger.warning(
            "query_fallback alert module unavailable for model %s: %s",
            getattr(bound_query.model, "id", "?"),
            import_exc,
        )
        return

    dims_by_name = dict(getattr(bound_query, "resolved_dimensions_by_name", {}) or {})
    for dim in bound_query.resolved_dimensions:
        dims_by_name.setdefault(dim.name, dim)
    measures_by_name = {m.name: m for m in bound_query.resolved_measures}

    raw_sql = (getattr(bound_query.logical_query, "raw_query", "") or "")[:500]

    for kind, name in bound_query.uses_invalid_objects:
        try:
            if kind == "dimension":
                obj = dims_by_name.get(name)
                obj_id = getattr(obj, "id", None) if obj else None
                await record_alert(
                    db,
                    model_id=bound_query.model.id,
                    severity=SEVERITY_WARNING,
                    category=CATEGORY_QUERY_FALLBACK,
                    title=f"Query used invalid dimension: {name}",
                    detail=raw_sql,
                    related_object_type=OBJECT_DIMENSION,
                    related_object_id=obj_id,
                )
            elif kind == "measure":
                obj = measures_by_name.get(name)
                obj_id = getattr(obj, "id", None) if obj else None
                await record_alert(
                    db,
                    model_id=bound_query.model.id,
                    severity=SEVERITY_WARNING,
                    category=CATEGORY_QUERY_FALLBACK,
                    title=f"Query used invalid measure: {name}",
                    detail=raw_sql,
                    related_object_type=OBJECT_MEASURE,
                    related_object_id=obj_id,
                )
        except Exception as alert_exc:
            # Never let an alert write block the user query — but log
            # the failure so the operator notices if every attempt
            # is failing (e.g. a broken connection or a migration
            # that hasn't run).
            logger.warning(
                "query_fallback alert failed for %s:%s on model %s: %s",
                kind,
                name,
                getattr(bound_query.model, "id", "?"),
                alert_exc,
            )
            continue


async def _ensure_valid_user_defined_attributes(
    bound_query: BoundQuery,
    db: AsyncSession,
) -> None:
    """Fail fast when the query references invalidated UDAs."""
    uda_ids: set[object] = set()

    for dim in bound_query.resolved_dimensions:
        uda_id = getattr(dim, "user_defined_attribute_id", None)
        if uda_id:
            uda_ids.add(uda_id)

    for measure in bound_query.resolved_measures:
        uda_id = getattr(measure, "user_defined_attribute_id", None)
        if uda_id:
            uda_ids.add(uda_id)

    # A filter names a field the binder resolved from the deployed snapshot,
    # including filter-only (curation-hidden) dimensions; draft rows never
    # decide which attribute a deployed query uses.
    dims_by_name = {
        **(getattr(bound_query, "resolved_filter_dimensions_by_name", {}) or {}),
        **(getattr(bound_query, "resolved_dimensions_by_name", {}) or {}),
    }
    if not dims_by_name:
        dims_by_name = {d.name: d for d in bound_query.resolved_dimensions}

    for f in bound_query.resolved_filters:
        uda_id = getattr(dims_by_name.get(f.dimension_name), "user_defined_attribute_id", None)
        if uda_id:
            uda_ids.add(uda_id)

    if not uda_ids:
        return

    from src.semantic.snapshot_resolver import invalid_user_defined_attributes

    invalid = await invalid_user_defined_attributes(
        db, uda_ids, getattr(bound_query, "deployed_shape", None),
    )
    for name, detail in sorted(invalid.values()):
        raise ValueError(f"User-defined attribute '{name}' is invalid: {detail}")


async def _resolve_aggregate_target_dialect(
    aggregate, db: AsyncSession,
) -> str | None:
    """Resolve the SQL dialect from the aggregate/pocket target connection."""
    tid = getattr(aggregate, "target_id", None)
    if tid is None:
        return None
    target = await db.get(DataTarget, tid)
    if target is None:
        return None
    conn = await db.get(ProjectConnection, target.project_connection_id)
    if conn is None:
        return None
    return _connection_dialect(conn)
