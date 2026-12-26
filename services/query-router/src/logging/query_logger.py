"""
Query Logger — writes QueryLog, QueryMissLog, and RouteLog entries
to the tenant metadata DB after each query execution.
"""
from __future__ import annotations

import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import json
from hashlib import sha256
from datetime import datetime, timezone
from typing import Optional

import logging

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

from shared.artifact_build_binding import (
    ArtifactBuildBinding,
    binding_from_model,
    current_binding,
)
from shared.db.models import ModelVersion, PocketDefinition, QueryLog, QueryMissLog, RouteLog
from shared.fingerprint_saving import CACHE_HIT_STATUS
from shared.miss_reason_taxonomy import (
    merge_miss_reason as _merge_miss_reason,
    miss_excluded_from_optimization,
)
from shared.model_change_impact import model_change_impact
from shared.query_log_client_kinds import (
    INTERNAL_SPLIT_PROTOCOL,
    OPTIMIZER_EXCLUDED_CLIENT_KINDS,
    OPTIMIZER_EXCLUDED_ROUTE_TYPES,
)
from shared.pocket.fingerprint import predicate_set_hash
from src.routing.pocket_population_predicates import population_filter
from src.logging.request_timing import current_response_ms
from src.ir.logical_query import BoundQuery, RouteDecision
from src.routing.aggregate_matcher import AggregateSkipReason
from src.semantic.snapshot_resolver import _snapshot_has_shape
from src.logging.usage_trace import BoundUsageTrace, merge_child_usage


_authenticated_actor: ContextVar[str | None] = ContextVar("query_log_actor", default=None)
_actor_account_id: ContextVar[uuid.UUID | None] = ContextVar("query_log_actor_account", default=None)
_display_identity: ContextVar[str | None] = ContextVar("query_log_display_identity", default=None)


@contextmanager
def authenticated_query_actor(
    identity: str, *, account_id: uuid.UUID | None = None, display_identity: str | None = None,
):
    """Retain the authenticated actor across simulated and nested execution.

    The effective identity still drives binding, RLS and workload replay.
    Context-local attribution also covers failures and composite operand logs.
    """
    token = _authenticated_actor.set(identity)
    account_token = _actor_account_id.set(account_id)
    display_token = _display_identity.set(display_identity)
    try:
        yield
    finally:
        _display_identity.reset(display_token)
        _actor_account_id.reset(account_token)
        _authenticated_actor.reset(token)


def query_actor_identity(user_identity: str | None) -> str | None:
    # Non-simulating entry points already pass their authenticated identity.
    return _authenticated_actor.get() or user_identity


def query_actor_account_id() -> uuid.UUID | None:
    return _actor_account_id.get()


def query_display_identity() -> str | None:
    return _display_identity.get()


@dataclass(frozen=True)
class PendingPocketCredit:
    """An eligible physical pocket read awaiting composite acceptance."""

    pocket_id: uuid.UUID
    model_id: Optional[uuid.UUID]
    query_fingerprint: str
    execution_ms: int


_internal_split_execution: ContextVar[list[BoundUsageTrace | None] | None] = ContextVar(
    "internal_split_execution", default=None,
)
_internal_split_pocket_credits: ContextVar[tuple[PendingPocketCredit, ...] | None] = ContextVar(
    "internal_split_pocket_credits", default=None,
)


@contextmanager
def internal_split_execution():
    """Mark child observations without changing query parsing or governance."""
    traces: list[BoundUsageTrace | None] = []
    trace_token = _internal_split_execution.set(traces)
    credit_token = _internal_split_pocket_credits.set(())
    try:
        yield traces
    finally:
        _internal_split_pocket_credits.reset(credit_token)
        _internal_split_execution.reset(trace_token)


def is_internal_split_execution() -> bool:
    return _internal_split_execution.get() is not None


def capture_split_usage(bound, decision, tenant_id) -> None:
    traces = _internal_split_execution.get()
    if traces is None:
        return
    try:
        refs, objects = _usage_refs(bound)
        trace = BoundUsageTrace.from_bound(bound, decision, tenant_id, refs, objects)
    except (AttributeError, KeyError, TypeError, ValueError):
        trace = None
    traces.append(trace)


def pending_split_pocket_credits() -> tuple[PendingPocketCredit, ...]:
    """Return this split child context's immutable, uncommitted credits."""
    return _internal_split_pocket_credits.get() or ()


def _stage_split_pocket_credit(credit: PendingPocketCredit) -> bool:
    pending = _internal_split_pocket_credits.get()
    if pending is None:
        return False
    _internal_split_pocket_credits.set((*pending, credit))
    return True


async def accept_split_pocket_credits(
    db: AsyncSession,
    credits: tuple[PendingPocketCredit, ...],
) -> None:
    """Publish child pocket credit only after its enclosing answer is accepted.

    An accepted nested split transfers its credits to the enclosing child
    context. Only the outermost accepted response writes pocket counters.
    """
    if not credits:
        return
    pending = _internal_split_pocket_credits.get()
    if pending is not None:
        _internal_split_pocket_credits.set((*pending, *credits))
        return
    for credit in credits:
        await _apply_pocket_credit(db, credit)


def _workload_fingerprint(bound_query: BoundQuery) -> str:
    """Keep selected populations and binding subjects in separate history rows.

    The parser's shape identity stays unchanged for routing. The logging owner
    qualifies that identity for every history writer and miss upsert, using the
    existing key. A bind verdict for one policy subject cannot own another's
    demand. Canonicalise set-valued subject fields across processes.
    """
    logical = bound_query.logical_query
    fingerprint = logical.query_fingerprint
    group = getattr(logical, "composed_fact_group_id", None)
    if group is not None:
        fingerprint = sha256(f"{fingerprint}:{group}".encode()).hexdigest()
    principal = getattr(bound_query, "workload_principal", None)
    if principal is not None:
        from shared.workload_binding import serialized_workload_principal

        subject = serialized_workload_principal(principal)
        for key in ("roles", "groups"):
            subject[key] = sorted(subject[key])
        context = {"principal": subject, "protocol": logical.protocol,
                   "dialect": getattr(logical, "input_dialect", "postgres")}
        caller = getattr(bound_query, "workload_caller", None)
        if caller is not None:
            context["caller"] = caller.model_dump(mode="json")
        fingerprint = sha256((fingerprint + json.dumps(context, sort_keys=True)).encode()).hexdigest()
    return fingerprint


async def _source_baseline_ms(
    db: AsyncSession,
    model_id: Optional[uuid.UUID],
    fingerprint: str,
) -> float:
    """Average source-route execution time (ms) for this query fingerprint.

    F-005-08 (Bug-2251): the baseline against which pocket "time saved" is
    measured — what the same query cost when it ran against the source. Returns
    0.0 when no source-routed run is on record (then no saving is credited).

    Bug-6426: the result cache stores source-routed results, so an in-TTL
    re-serve writes a ``route_type="source"`` row with ``execution_ms=0`` and
    ``cache_status="cache_hit"``. Averaging those zeros drags the baseline toward
    0 and UNDERSTATES the pocket "time saved" credited on real executions.
    Exclude cache re-serves so the baseline reflects real source runtimes only.
    """
    if not model_id or not fingerprint:
        return 0.0
    result = await db.execute(
        select(func.avg(QueryLog.execution_ms)).where(
            QueryLog.model_id == model_id,
            QueryLog.query_fingerprint == fingerprint,
            QueryLog.route_type == "source",
            QueryLog.status == "success",
            QueryLog.cache_status.is_distinct_from(CACHE_HIT_STATUS),
            QueryLog.client_kind.is_(None)
            | QueryLog.client_kind.notin_(OPTIMIZER_EXCLUDED_CLIENT_KINDS),
            QueryLog.route_type.notin_(OPTIMIZER_EXCLUDED_ROUTE_TYPES),
        )
    )
    avg = result.scalar_one_or_none()
    return float(avg) if avg is not None else 0.0


async def _apply_pocket_credit(db: AsyncSession, credit: PendingPocketCredit) -> None:
    """Apply the atomic counter update and same-workload savings calculation."""
    baseline_ms = await _source_baseline_ms(
        db, credit.model_id, credit.query_fingerprint,
    )
    saved = max(int(baseline_ms) - max(credit.execution_ms, 0), 0) if baseline_ms else 0
    now = datetime.now(timezone.utc)
    await db.execute(
        update(PocketDefinition)
        .where(PocketDefinition.id == credit.pocket_id)
        .values(
            last_access_at=now,
            last_match_at=now,
            hit_count=func.coalesce(PocketDefinition.hit_count, 0) + 1,
            time_saved_ms_total=(
                func.coalesce(PocketDefinition.time_saved_ms_total, 0) + saved
            ),
        )
    )


def _merge_predicate_variant(
    existing: Optional[list],
    predicates: list[dict],
    now: datetime,
    *,
    window_hours: int | None = None,
) -> list[dict]:
    """Accumulate a per-literal-variant predicate breakdown on a miss row.

    F-005-14 (Bug-2256): a QueryMissLog row is keyed on the literal-free
    fingerprint, so ``predicates_json`` only ever holds the latest variant. This
    keeps cumulative counts alongside windowed ``demand_buckets`` for each
    literal slice. The configured sweep window supplies retention; overflow
    becomes a bounded relaxation summary rather than losing source demand.
    """
    from shared.pocket.demand import merge_predicate_variant

    return merge_predicate_variant(existing, predicates, now, window_hours=window_hours)


# ``object_type`` of a user-defined attribute in ``semantic_object_refs``; the
# consumer is model-service ``api/impact_usage.py`` (``USER_DEFINED_ATTRIBUTE``).
_USER_DEFINED_ATTRIBUTE = "user_defined_attribute"


def _usage_refs(bound_query: BoundQuery) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """Stable usage references produced by semantic binding.

    Returns ``(column_usage_refs, semantic_object_refs)``, both persisted on the
    bind RouteLog so model-service does not need to guess table identity later
    from free-form SQL. Roles remain separate: one column selected and filtered
    in the same query is two semantic references.

    ``column_usage_refs`` is the PHYSICAL layer — one entry per bound
    ``ModelColumn``. Unchanged contract.

    ``semantic_object_refs`` closes the hole that leaves (Bug-8483). A
    calculated measure, a variant measure, or a UDA-backed measure/dimension has
    no ``source_column_id``, so binding produces no physical column for it and
    the consumer previously saw NOTHING — a physical column feeding a heavily
    used calculated measure reported zero usage, and a modeller reading that can
    drop it and break every downstream consumer. Recording the semantic object
    identity lets model-service expand it through the dependency closure it
    already owns (calc references, variant lineage, UDA column refs), which is
    where that knowledge lives; the query-router does not carry the
    expression-resolution machinery and this is the hot query path.

    Only objects that contributed ZERO physical columns are listed, so an
    ordinary directly-bound measure is still counted exactly once, through
    ``column_usage_refs`` alone.
    """
    refs: list[dict[str, str]] = []
    seen: set[tuple[str, str, str, str]] = set()
    # (object_type, object_id, role) -> object name, for objects that produced
    # no physical column; and the same key set for those that did.
    observed: dict[tuple[str, str, str], str] = {}
    covered: set[tuple[str, str, str]] = set()

    def add(column_id, semantic_type: str, semantic_id, name: str, role: str) -> bool:
        """Record a physical column reference. True when one was supplied.

        The return value reports whether the SEMANTIC OBJECT resolved to a
        physical column, not whether a new row was appended — a repeated
        reference is deduped but the object is still covered.
        """
        if not column_id:
            return False
        key = (str(column_id), semantic_type, str(semantic_id or ""), role)
        if key not in seen:
            seen.add(key)
            refs.append({
                "column_id": str(column_id),
                "semantic_type": semantic_type,
                "semantic_id": str(semantic_id or ""),
                "semantic_name": str(name or ""),
                "role": role,
            })
        return True

    def note_object(object_type: str, object_id, name: str, role: str, has_column: bool) -> None:
        if not object_id:
            return
        key = (object_type, str(object_id), role)
        if has_column:
            covered.add(key)
        else:
            observed.setdefault(key, str(name or ""))

    def add_dimension(dimension, role: str) -> None:
        if dimension is None:
            return
        # The binder wraps a measure referenced outside an aggregate as a
        # synthetic dimension carrying the MEASURE's id. Record BOTH the physical
        # ref and the object note under its real object type — writing
        # ``semantic_type: "dimension"`` next to a measure id makes the persisted
        # trace self-inconsistent and would send any future consumer of
        # ``semantic_type`` looking up a dimension that does not exist.
        object_type = (
            "measure" if getattr(dimension, "is_measure_as_dimension", False) else "dimension"
        )
        # "Covered" means the dimension's OWN VALUE resolved to a physical
        # column. Only ``source_column_id`` says that (Bug-8697). A flat
        # dimension has no caption column any more (Bug-10630); a hierarchy-level
        # caption is its own resolved dimension and is credited as such.
        has_column = add(
            getattr(dimension, "source_column_id", None),
            object_type,
            getattr(dimension, "id", None),
            getattr(dimension, "name", ""),
            role,
        )
        note_object(
            object_type,
            getattr(dimension, "id", None),
            getattr(dimension, "name", ""),
            role,
            has_column,
        )

    for dimension in bound_query.resolved_dimensions:
        add_dimension(dimension, "select")
    for measure in bound_query.resolved_measures:
        # "Covered" means the measure's OWN VALUE resolved to a physical column.
        # Only ``source_column_id`` says that. Everything below is an AUXILIARY
        # dependency — a column the measure additionally reads, not the column it
        # IS — and an auxiliary column must never make the measure count as
        # bound. If it did, a UDA-backed or calculated semi-additive measure
        # would be marked covered by its account column alone, emit no
        # ``semantic_object_ref``, and its real inputs (the UDA's columns, the
        # calc expression's measures) would never be expanded — zero usage for
        # columns the measure cannot run without, which is Bug-8483 exactly.
        has_column = add(
            getattr(measure, "source_column_id", None),
            "measure",
            getattr(measure, "id", None),
            getattr(measure, "name", ""),
            "measure",
        )
        # Auxiliary columns are emitted ONLY for a covered measure, so the two
        # lists keep partitioning the query's semantic references. An uncovered
        # measure contributes nothing here and gets every one of these columns
        # from its dependency closure instead, which already walks
        # ``semi_additive_account_column_id``, ``resolved_date_col_id`` and
        # ``date_dimension_column_id``. Either way each column is recorded
        # exactly once, so Bug-8696 stays fixed for both shapes.
        #
        # ``measure_date`` is ONE role for two pointers, not one role each. They
        # are two schema fields naming the SAME dependency — "the calendar column
        # this measure reads for its period boundaries" — and in a real model
        # they routinely resolve to the same physical column (verified live:
        # modely's base_amount_ytd has resolved_date_col_id ==
        # date_dimension_column_id == business_date). Under two roles that one
        # dependency produced two references and the panel showed hit_count=2 for
        # a single query, while a model whose two fields differ showed 1 each.
        # ``seen`` dedupes on (column_id, type, semantic_id, role), so a single
        # role collapses the coincident case and still records both columns when
        # they genuinely differ.
        if has_column:
            for attr, role in (
                ("semi_additive_account_column_id", "measure_account"),
                ("resolved_date_col_id", "measure_date"),
                ("date_dimension_column_id", "measure_date"),
            ):
                add(
                    getattr(measure, attr, None),
                    "measure",
                    getattr(measure, "id", None),
                    getattr(measure, "name", ""),
                    role,
                )
            # Bug-11011: the default date dimension can be a user-defined
            # attribute of type date instead of a column. It has no column id
            # to record here; name the attribute, and the model service
            # expands it to the columns it is built from, as it does for every
            # object listed in ``semantic_object_refs``. An uncovered measure
            # reaches the same columns through its own closure.
            date_attribute_id = getattr(measure, "date_dimension_uda_id", None)
            if date_attribute_id:
                observed.setdefault(
                    (_USER_DEFINED_ATTRIBUTE, str(date_attribute_id), "measure_date"),
                    "",
                )
        note_object(
            "measure",
            getattr(measure, "id", None),
            getattr(measure, "name", ""),
            "measure",
            has_column,
        )

    dimensions_by_name: dict[str, object] = {}
    for key, dimension in (
        getattr(bound_query, "resolved_dimensions_by_name", {}) or {}
    ).items():
        dimensions_by_name[str(key).casefold()] = dimension
        name = getattr(dimension, "name", None)
        if name:
            dimensions_by_name[str(name).casefold()] = dimension
    for dimension in bound_query.resolved_dimensions:
        name = getattr(dimension, "name", None)
        if name:
            dimensions_by_name.setdefault(str(name).casefold(), dimension)

    filtered_names: set[str] = set()
    for query_filter in bound_query.resolved_filters:
        filtered_names.add(str(query_filter.dimension_name).casefold())
        add_dimension(
            dimensions_by_name.get(str(query_filter.dimension_name).casefold()),
            "filter",
        )
    # Bug-5488's ``where_referenced_dimensions`` is the WHOLE WHERE subtree, so a
    # dimension that already produced a resolvable LogicalFilter appears in both
    # collections whenever ANY OTHER conjunct was unrepresentable. Recording both
    # made one predicate two references — and the count then depended on whether
    # an unrelated conjunct happened to be parseable, which is the same
    # "identical reference, different number" harm as the calendar pointers.
    # Only genuinely unfiltered WHERE dimensions get the ``where`` role.
    for name in getattr(bound_query, "where_referenced_dimensions", set()) or set():
        if str(name).casefold() in filtered_names:
            continue
        add_dimension(dimensions_by_name.get(str(name).casefold()), "where")

    for expression in getattr(bound_query, "bound_derived_expressions", []) or []:
        for column in getattr(expression, "inputs", []) or []:
            add(
                getattr(column, "column_id", None),
                "derived_expression",
                getattr(expression, "expression_fingerprint", ""),
                getattr(column, "logical_name", None)
                or getattr(column, "physical_column", ""),
                "derived",
            )

    semantic_objects = [
        {
            "object_type": object_type,
            "object_id": object_id,
            "object_name": name,
            "role": role,
        }
        for (object_type, object_id, role), name in observed.items()
        if (object_type, object_id, role) not in covered
    ]
    return refs, semantic_objects


def _workload_dependency_trace(bound_query: BoundQuery) -> dict:
    """The current request's bound/rendered dependencies, also persisted in logs."""
    from shared.schemas.measure_kinds import is_derived
    from shared.workload_binding import serialized_workload_principal

    lq = bound_query.logical_query
    # Parser-classified bare projections and renderer-consumed defaults are
    # complementary witnesses; an explicit aggregate consumes no plain default.
    bare_names = {str(name).lower() for name in getattr(lq, "ungrouped_bare_columns", ()) or ()}
    grouped = bool(lq.grain) or getattr(lq, "explicit_empty_grouping", False) is True
    source_evidence = getattr(bound_query, "source_evidence", None)
    default_measure_ids = [str(measure.id) for measure in bound_query.resolved_measures
        if getattr(measure, "id", None) is not None and grouped and
        not is_derived(measure) and
        (measure.name.lower() in bare_names or getattr(lq, "select_star", False) is True)]
    caller = getattr(bound_query, "workload_caller", None)
    return {
        "principal": serialized_workload_principal(getattr(bound_query, "workload_principal", None)),
        "caller": caller.model_dump(mode="json") if caller is not None else None,
        "resolved_measures": [measure.name for measure in bound_query.resolved_measures],
        "fact_group_id": getattr(lq, "composed_fact_group_id", None),
        "relation_aliases": dict(getattr(lq, "relation_aliases", {}) or {}),
        "default_aggregation_measure_ids": sorted(set(default_measure_ids) | set(
            getattr(source_evidence, "default_aggregation_measure_ids", None) or (),
        )),
        "source_join_ids": getattr(source_evidence, "join_ids", None),
    }


async def log_query(
    db: AsyncSession,
    bound_query: BoundQuery,
    decision: RouteDecision,
    execution_ms: int,
    rows_returned: int,
    bytes_processed: int,
    user_identity: Optional[str] = None,
    persona_id: Optional[uuid.UUID] = None,
    client_kind: Optional[str] = None,
    security_rules_applied: Optional[list[dict]] = None,
    cache_status: Optional[str] = None,
    named_query_id: Optional[uuid.UUID] = None,
    named_query_fallback_reason: Optional[str] = None,
    log_id: Optional[uuid.UUID] = None,
    parent_log_id: Optional[uuid.UUID] = None,
    parent_usage: tuple[BoundUsageTrace | None, ...] | None = None,
    tenant_id: str | None = None,
    persona=None,
) -> QueryLog:
    """Write a QueryLog row and pipeline trace RouteLog rows. Return the QueryLog.

    A composite answer passes its own ``log_id`` for its line, and that id as
    ``parent_log_id`` for each operand line.

    Bug-6426: ``cache_status`` distinguishes an in-TTL result-cache re-serve
    (``"cache_hit"``) from a real route execution (``"live"``/None). The row
    keeps its original ``route_type`` for volume/top-user analytics, but a cache
    re-serve carries ``execution_ms=0``/``bytes_processed=0`` that are NOT real
    measurements — the acceleration-rate and cost-savings rollups exclude
    ``cache_hit`` rows so a cache re-serve is never counted as an acceleration
    hit nor averaged into savings.
    """
    log = QueryLog(
        id=log_id or uuid.uuid4(),
        parent_log_id=parent_log_id,
        model_id=bound_query.model.id,
        user_identity=user_identity,
        display_identity=query_display_identity(),
        actor_identity=query_actor_identity(user_identity),
        actor_account_id=query_actor_account_id(),
        protocol=(INTERNAL_SPLIT_PROTOCOL if is_internal_split_execution()
                  else bound_query.logical_query.protocol),
        raw_query=bound_query.logical_query.raw_query,
        query_fingerprint=_workload_fingerprint(bound_query),
        route_type=decision.route_type,
        aggregate_id=decision.aggregate_id,
        pocket_id=decision.pocket_id,
        named_query_id=named_query_id,
        named_query_fallback_reason=named_query_fallback_reason,
        persona_id=persona_id,
        client_kind=client_kind,
        rewritten_query=decision.rewritten_query,
        execution_ms=execution_ms,
        rows_returned=rows_returned,
        bytes_processed=bytes_processed,
        cache_status=cache_status,
        security_rules_applied=security_rules_applied or getattr(decision, "security_rules_applied", None),
        # The matcher's decision facts, for the optimizer
        # (architecture_aggregate-optimizer.md). None when the matcher did not run.
        required_grain=getattr(decision, "required_grain", None),
        requires_exact_grain=getattr(decision, "requires_exact_grain", None),
        fact_group_id=getattr(bound_query.logical_query, "composed_fact_group_id", None),
    )
    # Bug-8985: for an ordinary query, update pocket counters BEFORE the
    # QueryLog insert. The insert takes a KEY SHARE lock on the model row
    # (foreign key); reversing the model-deletion order can form a lock cycle.
    # Split children defer the same logger-owned update until the parent answer
    # is accepted, while preserving the child observation itself.
    # Bug-6426: a cache re-serve of a pocket-routed result did NOT execute the
    # pocket, so it must not re-increment the pocket's hit_count or credit more
    # time_saved — that would inflate pocket ROI/eviction telemetry the same way
    # it inflated acceleration metrics. Only a real pocket execution counts.
    if (
        decision.route_type == "pocket"
        and decision.pocket_id
        and cache_status != CACHE_HIT_STATUS
        and client_kind not in OPTIMIZER_EXCLUDED_CLIENT_KINDS
        and decision.route_type not in OPTIMIZER_EXCLUDED_ROUTE_TYPES
    ):
        try:
            pocket_id = uuid.UUID(str(decision.pocket_id))
        except (TypeError, ValueError):
            pocket_id = None
        if pocket_id is not None:
            credit = PendingPocketCredit(
                pocket_id=pocket_id,
                model_id=bound_query.model.id if bound_query and bound_query.model else None,
                query_fingerprint=_workload_fingerprint(bound_query) if bound_query else "",
                execution_ms=execution_ms,
            )
            if not _stage_split_pocket_credit(credit):
                await _apply_pocket_credit(db, credit)

    lq = bound_query.logical_query
    hierarchy_level_dims = [
        {
            "name": d.name,
            "hierarchy_id": str(getattr(d, "hierarchy_id", "")),
            "hierarchy_name": getattr(d, "hierarchy_name", ""),
            "ordinal": getattr(d, "hierarchy_level_ordinal", None),
        }
        for d in bound_query.resolved_dimensions
        if getattr(d, "is_hierarchy_level", False)
    ]
    if parent_usage is None:
        column_usage_refs, semantic_object_refs = _usage_refs(bound_query)
    else:
        try:
            column_usage_refs, semantic_object_refs = merge_child_usage(
                parent_usage, model=bound_query.model, tenant_id=tenant_id,
            )
        except (AttributeError, TypeError, ValueError):
            column_usage_refs, semantic_object_refs = None, None
    bind_detail = {
        # A null audit payload alone cannot distinguish an unrestricted run
        # from legacy history without an execution-time security record.
        "row_security_rule_count": (
            len(log.security_rules_applied) if isinstance(log.security_rules_applied, list)
            else 0 if log.security_rules_applied is None else None
        ),
        # Only the miss owner's committed decision can credit this
        # execution as optimiser demand. Cached/maintenance observations
        # and affected in-flight requests never reach that update.
        "counted_miss": False,
        "uses_invalid_objects": bool(getattr(bound_query, "uses_invalid_objects", None)),
        "resolved_dimensions": [d.name for d in bound_query.resolved_dimensions],
        "has_passthrough": getattr(bound_query, "has_passthrough_expressions", False),
        "filter_count": len(bound_query.resolved_filters),
        "hierarchy_level_dims": hierarchy_level_dims,
        "column_usage_refs": column_usage_refs,
        # Bug-8483: semantic objects with no direct physical column, for the
        # consumer's dependency-closure expansion. Always present (possibly
        # empty) once this producer version is deployed, so the consumer can
        # tell "no unexpanded objects" from "legacy log".
        "semantic_object_refs": semantic_object_refs,
        **_workload_dependency_trace(bound_query),
        "grouped_grain": getattr(decision, "grouped_grain", None),
        "required_statistics": getattr(decision, "required_statistics", None),
        "input_dialect": getattr(lq, "input_dialect", "postgres"),
    }
    # Bug-9127: the measured end-to-end response time of this request
    # (gateway time before the router call + router wall time so far).
    # Real for cache hits too, where execution_ms is the 0 sentinel.
    log.response_ms = current_response_ms()
    db.add(log)
    await db.flush()

    # Stage 1: Parser trace
    select_expr_summary = []
    for e in getattr(lq, "select_expressions", []):
        select_expr_summary.append({
            "raw": e.raw_text[:120],
            "class": e.classification,
            "agg_fn": e.agg_function,
            "col": e.inner_column,
            "lit": e.inner_literal,
            "alias": e.alias,
        })

    db.add(RouteLog(
        query_log_id=log.id,
        route_stage="parse",
        detail={
            "select_star": lq.select_star,
            "grain": lq.grain,
            "measures": lq.requested_measures,
            "dimensions": lq.requested_dimensions,
            "filters": [{"dim": f.dimension_name, "op": f.operator} for f in lq.filters],
            "order_by": lq.order_by,
            "limit": lq.limit,
            "offset": lq.offset,
            "fingerprint": lq.query_fingerprint[:16],
            "from_tables": getattr(lq, "from_tables", []),
            "syntax_warnings": getattr(lq, "syntax_warnings", []),
            "select_expressions": select_expr_summary,
            "having_raw": getattr(lq, "having_raw", None),
            "having_columns": getattr(lq, "having_columns", []),
            "has_unresolvable_where": getattr(lq, "has_unresolvable_where", False),
        },
    ))

    # Stage 2: Binder trace
    db.add(RouteLog(query_log_id=log.id, route_stage="bind", detail=bind_detail))

    # Stage 3: Route decision trace
    route_detail = {
        "route_type": decision.route_type,
        "reason": decision.reason,
        "aggregate_id": decision.aggregate_id,
        "pocket_id": decision.pocket_id,
    }
    pocket_skipped_reason = getattr(decision, "pocket_skipped_reason", None)
    if pocket_skipped_reason:
        route_detail["pocket_skipped_reason"] = pocket_skipped_reason
    agg_skipped = getattr(decision, "aggregate_skipped_reasons", None)
    if agg_skipped:
        route_detail["aggregate_skipped_reasons"] = agg_skipped
    filter_missing = getattr(decision, "filter_columns_missing", None)
    if filter_missing:
        route_detail["filter_columns_missing"] = list(filter_missing)
    db.add(RouteLog(
        query_log_id=log.id,
        route_stage="route",
        detail=route_detail,
    ))

    await db.commit()
    return log


async def log_query_failure(
    db: AsyncSession,
    bound_query: BoundQuery,
    decision: RouteDecision,
    execution_ms: int,
    user_identity: Optional[str] = None,
    persona_id: Optional[uuid.UUID] = None,
    client_kind: Optional[str] = None,
    error_type: str = "execution_error",
    error_detail: str = "",
    raw_query_override: Optional[str] = None,
    protocol_override: Optional[str] = None,
    named_query_id: Optional[uuid.UUID] = None,
    named_query_fallback_reason: Optional[str] = None,
) -> QueryLog:
    """Persist a failed query as a QueryLog row with status='error'.

    Bug-7674: pre-execution failures (parse/bind/persona-gate/route rejection)
    have no ``bound_query`` yet, so ``raw_query_override`` / ``protocol_override``
    let the caller supply the request's raw query and protocol for the row —
    without them a pre-execution failure would log an empty ``raw_query`` and a
    placeholder protocol, defeating support triage from the log viewer.
    """
    log = QueryLog(
        model_id=bound_query.model.id if bound_query and bound_query.model else None,
        user_identity=user_identity,
        display_identity=query_display_identity(),
        actor_identity=query_actor_identity(user_identity),
        actor_account_id=query_actor_account_id(),
        protocol=(
            INTERNAL_SPLIT_PROTOCOL if is_internal_split_execution() else (
                bound_query.logical_query.protocol if bound_query
                else (protocol_override or "unknown")
            )
        ),
        raw_query=(
            bound_query.logical_query.raw_query if bound_query
            else (raw_query_override or "")
        ),
        query_fingerprint=_workload_fingerprint(bound_query) if bound_query else "",
        route_type=decision.route_type if decision else "unknown",
        aggregate_id=getattr(decision, "aggregate_id", None) if decision else None,
        pocket_id=getattr(decision, "pocket_id", None) if decision else None,
        named_query_id=named_query_id,
        named_query_fallback_reason=named_query_fallback_reason,
        persona_id=persona_id,
        client_kind=client_kind,
        rewritten_query=getattr(decision, "rewritten_query", None) if decision else None,
        execution_ms=execution_ms,
        rows_returned=0,
        bytes_processed=0,
        status="error",
        error_type=error_type[:64],
        error_detail=error_detail[:2000],
    )
    db.add(log)
    await db.commit()
    return log


async def _demand_binding(
    db: AsyncSession,
    bound_query: BoundQuery,
    dimensions: list[str],
    measures: list[str],
) -> Optional[ArtifactBuildBinding]:
    """The served definition this miss counts toward, or None to ignore it.

    Constitution 4.13: after a redeploy only queries valid for the deployed
    model count as optimiser demand. A miss bound to the deployed definition
    counts. A miss bound to an earlier one (in flight across a deploy) counts
    toward the deployed definition only when ``shared.model_change_impact``,
    the rule publication applies, finds no change affecting it; otherwise it
    is ignored, whether its row was restarted already or does not exist yet
    (Bug-11712). The pointer is read under the model row's share lock, so a
    deploy cannot move it before this miss commits.
    """
    bound = binding_from_model(bound_query.model)
    if bound.version_id is None:
        # No served identity (legacy caller): nothing to compare.
        return bound
    model_id = bound_query.model.id
    current = await current_binding(db, model_id, share_lock=True)
    if current == bound:
        return bound
    if current.version_id is None:
        return None  # undeployed since bind: no query is valid for it
    if current.version_id != bound.version_id:
        snapshots = dict((await db.execute(
            select(ModelVersion.id, ModelVersion.snapshot_json).where(
                ModelVersion.model_id == model_id,
                ModelVersion.id.in_([bound.version_id, current.version_id]),
                ModelVersion.snapshot_unavailable.is_distinct_from(True),
            )
        )).all())
        old, new = snapshots.get(bound.version_id), snapshots.get(current.version_id)
        # Missing, placeholder or unusable history cannot prove valid demand.
        if not all(isinstance(snapshot, dict) and _snapshot_has_shape(snapshot) for snapshot in (old, new)):
            return None
        try:
            impact = model_change_impact(old, new)
        except (AttributeError, KeyError, TypeError, ValueError):
            # Malformed snapshot rows are not evidence of unchanged semantics.
            return None
        if impact.names_affected(dimensions, measures):
            return None
        if impact.trace_affected(_workload_dependency_trace(bound_query)):
            return None
        if impact.conformed_affected(
            dimensions, getattr(bound_query.logical_query, "composed_fact_group_id", None),
        ):
            return None
    return current


async def log_query_miss(
    db: AsyncSession,
    bound_query: BoundQuery,
    miss_reason: str,
    persona_id: Optional[uuid.UUID] = None,
    required_grain: list[str] | None = None,
    observed_at: datetime | None = None,
    query_log_id: uuid.UUID | None = None,
) -> None:
    """
    Upsert a QueryMissLog entry keyed on
    ``(model_id, query_fingerprint, persona_id)``.

    Bug-6726: uses PostgreSQL ``INSERT ... ON CONFLICT DO UPDATE`` so
    concurrent queries with the same key do not raise an IntegrityError
    on the unique constraint ``uq_query_miss_logs_model_fingerprint_persona``.
    The previous SELECT-then-INSERT pattern raced under concurrent identical
    queries and the resulting 500 propagated into the user query path.

    Misses under different personas are tracked as separate rows so
    the optimizer can partition its workload scan per persona.
    Global (persona_id = NULL) misses still dedupe across repeat
    occurrences because the unique constraint declares ``NULLS NOT
    DISTINCT`` (migration 0041).
    """
    # The binder already determined that no aggregate can serve this query.
    # Commit the caller's audit event while leaving the trace uncounted.
    if getattr(bound_query, "uses_invalid_objects", None):
        await db.commit()
        return

    fingerprint = _workload_fingerprint(bound_query)
    model_id = bound_query.model.id
    # Query-local aggregate operands are not declared model measures. Preserve
    # their workload history, but do not recommend an unrepresentable build.
    if any(getattr(m, "is_query_only", False) is True for m in bound_query.resolved_measures):
        miss_reason = f"aggregate_skip:{AggregateSkipReason.QUERY_ONLY_MEASURE}"
    # Stored whole: the joined codes are read back one by one, so a cut code
    # would be lost or read as another (query_miss_logs.miss_reason is TEXT).
    stored_reason = miss_reason
    # Share the successful execution's timestamp with history consumers. The
    # miss is written afterwards; using its later clock time would omit the
    # first execution from a newly restarted demand period.
    now = observed_at if observed_at is not None else datetime.now(timezone.utc)

    lq = bound_query.logical_query

    # F-009-20: passthrough / complex-SQL binding keeps RAW (unresolved) filter
    # names on the query object so the SOURCE rewrite can still see them
    # (binder.py's ``has_complex_sql`` branch). Those names may not be model
    # columns, and they must not reach optimizer telemetry — a pocket or
    # predicate variant built from a column the model does not have can never
    # match. Drop unbound filter names from the telemetry predicates ONLY on the
    # passthrough path; a non-passthrough query's filters are all guaranteed
    # bound by the binder (it raises ``SemanticBindingError`` on an unknown
    # filter column otherwise). Hidden dimensions used only in a WHERE are BOUND
    # — ``dim_type_by_name`` (typed for both visible and hidden filter dims) and
    # ``where_referenced_dimensions`` cover them — so they are kept.
    # ``is True`` (not truthiness): the real LogicalQuery flags are bools; the
    # strict check keeps a mock/stub logical query from being treated as a
    # passthrough and silently dropping filters.
    _is_passthrough = (
        getattr(lq, "has_complex_sql", False) is True
        or getattr(lq, "has_unresolvable_where", False) is True
    )
    _bound_filter_names = (
        set(bound_query.resolved_dimensions_by_name or {})
        | {getattr(d, "name", None) for d in bound_query.resolved_dimensions}
        | {getattr(m, "name", None) for m in bound_query.resolved_measures}
        | set(getattr(bound_query, "dim_type_by_name", {}) or {})
        | set(getattr(bound_query, "where_referenced_dimensions", set()) or set())
    )
    telemetry_filters = [
        f
        for f in bound_query.resolved_filters
        if (not _is_passthrough) or f.dimension_name in _bound_filter_names
    ]

    predicates_json = [population_filter(f) for f in telemetry_filters]

    # The aggregate matcher requires both GROUP BY and WHERE filter dimensions
    # in the grain (aggregate_matcher.py: required_grain = requested_grain |
    # filter_dimension_names). Record the same full set here so the telemetry
    # snapshot delivered to the AI optimiser contains a complete grain — omitting
    # filter dimensions would cause the LLM to recommend under-specified aggregates
    # that the matcher would immediately reject.
    filter_dim_names = {
        f.dimension_name
        for f in telemetry_filters
        if f.dimension_name
    }
    all_dimensions = sorted(
        {d.name for d in bound_query.resolved_dimensions} | filter_dim_names
    )
    measures_list = [m.name for m in bound_query.resolved_measures]
    full_grain: list[str]
    if required_grain is not None:
        full_grain = list(required_grain)
    else:
        full_grain = sorted(
            set(lq.grain) | filter_dim_names
        )

    if getattr(lq, "has_unresolvable_where", False) is True:
        # Do not record a partial flat extract as if it were the whole
        # predicate (an OR would be taught as an AND). The raw query and
        # has_unresolvable_where are the record. Every referenced dimension
        # still belongs in the grain the optimiser is asked to cover.
        predicates_json = []
        referenced = {
            str(name)
            for name in (getattr(bound_query, "where_referenced_dimensions", None) or ())
            if name
        }
        all_dimensions = sorted(set(all_dimensions) | referenced)
        full_grain = sorted(set(full_grain) | referenced)

    # Bug-11558/Bug-11712: the served definition this miss counts toward.
    served = await _demand_binding(db, bound_query, all_dimensions, measures_list)
    if served is None:
        await db.commit()  # ends the transaction and its share lock
        return

    from shared.config.resolver import get_setting_model_or_system

    demand_window_hours = int(await get_setting_model_or_system(
        "ai_scheduler.lookback_hours", tenant_session=db, model_id=model_id,
    ))
    initial_variants = _merge_predicate_variant(
        None, predicates_json, now, window_hours=demand_window_hours,
    )
    observed_variants = initial_variants
    initial_reasons = _merge_miss_reason(None, stored_reason, now)

    table = QueryMissLog.__table__

    insert_stmt = pg_insert(table).values(
        id=uuid.uuid4(),
        model_id=model_id,
        query_fingerprint=fingerprint,
        persona_id=persona_id,
        miss_reason=stored_reason,
        requested_dimensions=all_dimensions,
        requested_measures=measures_list,
        requested_grain=full_grain,
        occurrence_count=1,
        first_seen_at=now,
        last_seen_at=now,
        predicates_json=predicates_json,
        predicate_variants_json=initial_variants,
        miss_reason_counts_json=initial_reasons,
        has_unresolvable_where=lq.has_unresolvable_where,
        has_complex_sql=lq.has_complex_sql,
        served_version_id=served.version_id,
        served_deploy_epoch=served.epoch,
    )

    upsert_stmt = insert_stmt.on_conflict_do_update(
        constraint="uq_query_miss_logs_model_fingerprint_persona",
        set_={
            "occurrence_count": table.c.occurrence_count + 1,
            "last_seen_at": func.greatest(table.c.last_seen_at, now),
            "requested_dimensions": all_dimensions,
            "requested_measures": measures_list,
            "requested_grain": full_grain,
            # The rollup carries structured demand. Publication replays the
            # governed execution from QueryLog, which owns the statement text.
            # Clear copies left by older writers when their rollup is updated.
            "normalized_query": None,
            "candidate_aggregate_id": None,
            "predicates_json": predicates_json,
            "has_unresolvable_where": lq.has_unresolvable_where,
            "has_complex_sql": lq.has_complex_sql,
            # A caller without a served identity never erases a recorded one.
            "served_version_id": func.coalesce(
                insert_stmt.excluded.served_version_id, table.c.served_version_id,
            ),
            "served_deploy_epoch": func.coalesce(
                insert_stmt.excluded.served_deploy_epoch, table.c.served_deploy_epoch,
            ),
        },
    ).returning(
        table.c.id,
        table.c.occurrence_count,
        table.c.predicate_variants_json,
        table.c.miss_reason_counts_json,
        table.c.miss_reason,
        table.c.first_seen_at,
    )

    result = await db.execute(upsert_stmt)
    row = result.fetchone()
    period_start = row.first_seen_at if row is not None else now

    # F-005-14: merge per-literal-variant hit breakdown.  On insert
    # (occurrence_count == 1) the initial_variants are already correct;
    # on conflict (occurrence_count > 1) we must merge the new variant
    # into the existing list using the Python helper.
    excluded = row is not None and row.occurrence_count > 1 and miss_excluded_from_optimization(
        row.miss_reason_counts_json, row.miss_reason,
    )
    if excluded:
        # Bug-11423: publication excluded the demand recorded under the prior
        # served definition. This miss is current-definition demand (it passed
        # _demand_binding), so the rollup restarts from it; the excluded counts
        # never reach the fresh workload and the exclusion does not outlive
        # the change it records.
        period_start = now
        await db.execute(
            update(table)
            .where(table.c.id == row.id)
            .values(
                occurrence_count=1,
                first_seen_at=now,
                last_seen_at=now,
                predicate_variants_json=initial_variants,
                miss_reason_counts_json=initial_reasons,
                miss_reason=stored_reason,
            )
        )
    elif row is not None and row.occurrence_count > 1:
        merged_variants = _merge_predicate_variant(
            row.predicate_variants_json, predicates_json, now,
            window_hours=demand_window_hours,
        )
        observed_variants = merged_variants
        # Bug-8071: merge the per-reason history in the same follow-up UPDATE.
        # It cannot be done in the ON CONFLICT SET clause for the same reason
        # the variants cannot: accumulating into a JSONB list needs the existing
        # value, which the conflict clause does not expose to Python.
        merged_reasons = _merge_miss_reason(
            row.miss_reason_counts_json,
            stored_reason,
            now,
            legacy_reason=row.miss_reason,
            legacy_occurrence_count=row.occurrence_count - 1,
            legacy_first_seen_at=row.first_seen_at,
        )
        await db.execute(
            update(table)
            .where(table.c.id == row.id)
            .values(
                predicate_variants_json=merged_variants,
                miss_reason_counts_json=merged_reasons,
                # Kept out of ON CONFLICT so RETURNING can expose the prior
                # reason used to initialize pre-histogram rows above.
                miss_reason=stored_reason,
            )
        )

    if query_log_id is not None:
        identity = predicate_set_hash(predicates_json)
        observed = next((v for v in observed_variants
                        if not v.get("overflow") and v["predicate_set_hash"] == identity), None)
        await db.execute(update(RouteLog).where(
            RouteLog.query_log_id == query_log_id, RouteLog.route_stage == "bind",
        ).values(detail=RouteLog.detail.op("||")({
            "counted_miss": True,
            "counted_miss_reason": stored_reason,
            "demand_period_start": period_start.isoformat(),
            "pocket_predicate_hash": identity,
            "pocket_observation_group": observed.get("observation_group") if observed is not None else "overflow",
            "demand_observed_at": now.isoformat(),
        })))
    await db.commit()
