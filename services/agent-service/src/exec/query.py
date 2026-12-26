"""Single-model query execution: structured tool call -> SQL -> query-router.

The agent emits a structured `query` tool call. We translate it to a
SELECT statement against the model's slug (which is also the catalog
name on the JDBC gateway), POST to the query router's /execute endpoint
with the caller's JWT, and return the rows + metadata.

Keeping SQL composition here (rather than asking the LLM to write SQL)
lets us enforce identifier quoting, value escaping, and structural
constraints centrally. The query-router's binder then validates that
every measure / dimension actually exists.
"""
from __future__ import annotations

import json
import logging
import os
import re
from collections import Counter
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.aggregate_quantiles import quantile_suffix_to_fraction
from shared.config.settings import get_settings
from shared.db.models import Dimension, Measure, Model
from shared.deploy_resolver_core import load_deployed_snapshot
from shared.error_sanitizer import CLIENT_MESSAGES, SourceFault
from shared.middleware.internal_bypass import internal_request_headers
from shared.result_members import ResultMembers, member_caption
from shared.schemas.measure_kinds import is_calculated, is_composite, is_time_variant
from shared.security.execute_contract import (
    row_security_denied_all,
    security_rules_from_execute_response,
)
from src.planning.disclosure import presentation_rule
from src.prompt.content import prompt_text
from src.tools.expressions import (
    FUNCTIONS, FieldRef, Literal, _quote_ident, _quote_literal, overall_avg_fields,
    windows_at_grain,
)
from src.tools.spec import QueryToolCall, ToolCallParseError, plan_field_name, validate_flat_filter

logger = logging.getLogger(__name__)
settings = get_settings()

# The LLM's default per-query row cap (see tools/spec.py — "Use 100 unless the
# user requests another limit"). Trend/time-series questions over a long window
# silently lose their tail at this cap (Bug-5351), so when a query groups by a
# date/time dimension and the LLM left the limit at the default, we raise the
# effective cap to a floor that covers e.g. a couple of years of daily rows.
_DEFAULT_LLM_LIMIT = 100
_TREND_LIMIT_FLOOR = int(os.environ.get("AGENT_TREND_LIMIT_FLOOR", "1000"))

def _time_axis_names(
    call: QueryToolCall, time_dimensions: Collection[str] | None,
) -> set[str]:
    """Selected aliases that are a time axis: a ref wrapping a date function
    (date_trunc/extract/date_part -- the ref's own expression), or a bare
    dimension the model declares as a time dimension (``is_time_dim``).
    Names are never inspected."""
    declared = set(time_dimensions or ())
    names: set[str] = set()
    for ref in (call.dimension_refs or []):
        if ref.is_date_fn:
            names.add(ref.alias)
        elif ref.is_bare and ref.alias in declared:
            names.add(ref.alias)
    return names


def _has_date_dimension(
    call: QueryToolCall, time_dimensions: Collection[str] | None = None,
) -> bool:
    return bool(_time_axis_names(call, time_dimensions))


def _is_chronological_trend(
    call: QueryToolCall, time_dimensions: Collection[str] | None = None,
) -> bool:
    """A chronological trend is grouped by a time axis and sorted ONLY by
    time-axis columns or their declared base date column (or not sorted). A
    sort by any other column means the ranking -- e.g. top-N months by
    revenue -- IS the business question, so the limit must be preserved."""
    axes = _time_axis_names(call, time_dimensions)
    if not axes:
        return False
    declared = set(time_dimensions or ())
    for s in call.sort:
        name = s.get("name") if isinstance(s, dict) else None
        if isinstance(name, str) and name and name not in axes and name not in declared:
            return False
    return True


# Bug-10833 / S6 — ranking WITH TIES. Router rejects SQL ``FETCH … WITH TIES``,
# so measure-ranked top-N expands the over-fetch and keeps equal-value peers at
# the Nth boundary instead of dropping them with a hard LIMIT N.
_RANKING_TIE_FETCH_MAX = 1000


def _ranking_metric_aliases(call: QueryToolCall) -> set[str]:
    """Metric ownership at the final result level for ordering and ties."""
    outer = getattr(call, "outer", None)
    if outer is not None:
        return {proj.alias for proj in outer.projection_refs}
    return set(call.measures or ()) | {proj.alias for proj in (call.projection_refs or [])}


def _ranking_sort_metric(call: QueryToolCall) -> str | None:
    """Primary sort field when this query is measure-ranked (highest / top-N).

    Dimension-only sorts (including chronological trends) keep strict LIMIT
    sentinel trimming. Measure or projection sorts receive boundary-tie keep.
    """
    sort = getattr(call, "sort", None) or []
    if not sort or not isinstance(sort[0], dict):
        return None
    name = sort[0].get("name")
    if not isinstance(name, str) or not name:
        return None
    if name in _ranking_metric_aliases(call):
        return name
    return None


def _sort_metric_value(row: Any, metric: str) -> Any:
    if not isinstance(row, dict):
        return None
    raw = row.get(metric)
    if raw is None or isinstance(raw, bool):
        return raw
    try:
        return Decimal(str(raw))
    except (InvalidOperation, ValueError):
        return raw


def _trim_overfetch(rows: list, cap: int) -> tuple[list, bool]:
    """Given rows fetched with ``LIMIT cap+1``, return ``(trimmed_rows,
    truncated)``. More than ``cap`` rows proves the result is truncated (M-001):
    drop the sentinel and report exactly ``cap``; otherwise the result is
    complete and must not be flagged as partial."""
    kept, has_more, _tie, _expand = _trim_ranking_overfetch(
        rows, cap, sort_metric=None, fetch_limit=cap + 1,
    )
    return kept, has_more


def _trim_ranking_overfetch(
    rows: list,
    cap: int,
    *,
    sort_metric: str | None,
    fetch_limit: int,
) -> tuple[list, bool, bool, bool]:
    """Trim an over-fetch, optionally keeping ties at the top-N boundary.

    Returns ``(kept, has_more, tie_at_boundary, needs_expand)``.

    ``needs_expand`` is true when the fetch ended on a tied boundary value and
    may still hide further tied peers — the caller should re-query with a
    larger LIMIT (Bug-10833). ``has_more`` is true when a strictly lower-
    ranked row exists beyond the kept tied set.
    """
    if cap < 1:
        return [], bool(rows), False, False
    if not rows:
        return [], False, False, False
    if sort_metric is None:
        if len(rows) > cap:
            return rows[:cap], True, False, False
        return list(rows), False, False, False
    if len(rows) < cap:
        return list(rows), False, False, False

    boundary = _sort_metric_value(rows[cap - 1], sort_metric)
    kept: list = []
    for i, row in enumerate(rows):
        if i < cap or _sort_metric_value(row, sort_metric) == boundary:
            kept.append(row)
        else:
            break
    tie_at_boundary = len(kept) > cap
    has_more = len(rows) > len(kept)
    needs_expand = (
        not has_more
        and len(rows) >= fetch_limit
        and _sort_metric_value(rows[-1], sort_metric) == boundary
    )
    return kept, has_more, tie_at_boundary, needs_expand


def _is_semantically_truncated(
    *, has_more: bool, limit_explicit: bool, tie_cap_reached: bool = False,
) -> bool:
    """Classify source overflow against the user's requested result shape.

    A cap chosen by the system makes the delivered answer incomplete when the
    sentinel proves that more rows exist. An explicit top-N remains complete
    when its full boundary tie set is resolved; an unresolved tie ceiling is
    partial even though the requested N was explicit.
    """
    return tie_cap_reached or (has_more and not limit_explicit)


def effective_limit(
    call: QueryToolCall, time_dimensions: Collection[str] | None = None,
) -> int:
    """The row cap actually applied to the SQL.

    Bug-5351 — a plain time-series trend left at the LLM's default limit loses
    its tail; we raise it to the trend floor so the whole series returns.
    H2-001 (review) — raise ONLY when the limit was defaulted (not explicitly
    requested by the user) AND the query is a chronological trend (not a
    measure-ranked top-N). Any user-requested limit — including exactly 100 —
    is the user's intent and is preserved verbatim.

    ``time_dimensions`` are the model's declared time dimensions
    (``is_time_dim``); without them only date-function refs count as a time
    axis."""
    limit = int(call.limit)
    if not getattr(call, "limit_explicit", False) and _is_chronological_trend(
        call, time_dimensions,
    ):
        return _TREND_LIMIT_FLOOR
    return limit


@dataclass
class QueryExecution:
    sql: str
    columns: list[str]
    rows: list[dict[str, Any]]
    rows_returned: int
    route_type: str
    routed_sql: str | None
    aggregate_id: str | None
    pocket_id: str | None
    execution_ms: int
    # Final untrimmed response count, distinct from the retained ranking rows.
    # The execution receipt records this count, including discarded lower ranks.
    router_rows_returned: int | None = None
    # The router's rows before agent presentation formatting. Used to build
    # the person-facing table when result values are withheld from the AI.
    governed_rows: list[dict[str, Any]] = field(default_factory=list)
    chart_members: ResultMembers = field(default_factory=dict)
    governed_members: ResultMembers = field(default_factory=dict)
    bound_field_ids: list[str] | None = None
    bound_source_columns: list[dict[str, str]] | None = None
    presentation_disclosures: list[str] = field(default_factory=list)
    # True only when the delivered answer is incomplete. An explicit top-N is a
    # complete answer to that bounded request even when the source has more rows.
    truncated: bool = False
    # R4-02: the row cap actually applied to this execution's SQL, including
    # metadata-derived time-dimension adjustments. Serialized as-is so the
    # Excel replay uses the same cap without recomputing from incomplete inputs.
    applied_limit: int = 100
    # True when the sentinel proved another row or the tie ceiling left the
    # boundary unresolved. Intentional top-N can still be complete when only
    # lower-ranked rows remain; tie_cap_reached distinguishes uncertainty.
    has_more: bool = False
    # Bug-8453: the row-security rule ids the router applied to THIS execution,
    # and whether they denied EVERY row. Without this the agent cannot tell
    # "there is no data for that question" (a fact about the business) from
    # "your row-security policy grants you no rows" (a fact about the caller's
    # permissions) — and it asserted the former, which is a false statement to
    # a business user, not merely a missing hint. Rule IDS only; never predicate
    # SQL, so surfacing it discloses no data and no policy logic.
    security_rules_applied: tuple[str, ...] = ()
    row_security_denied: bool = False
    # Bug-10812: the query-router execution receipt for THIS result. It is the
    # owner-side identity a presentation-only follow-up re-checks (under the
    # caller's current access) instead of executing the query again.
    receipt_id: str | None = None
    # True when multiple returned peers share the Nth ranking value.
    tie_at_boundary: bool = False
    # Authoritative facts about the Nth ranking value, computed before any
    # display formatting. An unresolved tie cap has no definitive peer count.
    ranking_boundary: dict[str, Any] | None = None
    # Router output names whose exact decimal values cross JSON as strings.
    decimal_columns: list[str] | None = None
    # Display formats carried by the executed bind. None means unavailable.
    measure_formats: dict[str, str | None] | None = field(default_factory=dict)
    deployment_identity: tuple[str, int] | None = None
    drill_scope: dict[str, Any] | None = None
    # Declared types keyed by the router's bound output names.
    column_types: dict[str, str] | None = None
    column_roles: dict[str, str] | None = None
    output_measure_ids: dict[str, str] | None = None
    route_reason: str | None = None
    cache_status: str | None = None
    # A newly composed answer used parts re-served from the result cache.
    cached_parts: bool = False
    freshness: dict[str, Any] | None = None
    persona_defaults_applied: bool = False


class QueryExecutionError(RuntimeError):
    """Wraps query-router 4xx/5xx so the pipeline can refuse politely."""


class RouterRefusalError(QueryExecutionError):
    """The query router refused the request with a public caller message."""


# The router's refusal type for measures asked by dimensions they do not go with.
MEASURES_NOT_AVAILABLE = "measures_not_available_by_dimensions"


class RouterPlanRefusalError(QueryExecutionError):
    """The query router declined the plan and said why, in words for the caller.

    Raised for a 422 whose body carries the router's own message (a field
    combination, a period, a shape the model cannot answer). It is not an
    access refusal: those are 403 and are never planned around. The text of
    the exception is the same as for any rejected query, so every caller that
    refuses on ``QueryExecutionError`` behaves as before; the direct query
    path may give ``public_message`` to the planner for one corrected plan.
    """

    def __init__(
        self, text: str, *, public_message: str, error_type: str | None,
        planner_reason: str | None = None,
    ) -> None:
        super().__init__(text)
        self.public_message = public_message
        self.error_type = error_type
        # What the planner is told for its one corrected plan, when the
        # router's wording is for the planner rather than the user.
        self.planner_reason = planner_reason or public_message


# Bug-11400: a plan whose calculated column uses a measure that is neither
# grouped nor aggregated is a planning slip the planner can correct once.
UNGROUPED_COLUMN = "ungrouped_column"
OVERALL_AVERAGE_MESSAGE = (
    "I could not calculate the overall average, because this measure is not a "
    "plain sum or average. Please ask without the overall average."
)
_FEEDBACK = json.loads(prompt_text("validation_feedback.json"))
UNGROUPED_COLUMN_MESSAGE = (
    "I could not run that query, because one of its values was used before "
    "it was totalled. Please try again or rephrase the question."
)


class SourceUnavailableError(QueryExecutionError):
    """The data could not be reached, so no wording of the question can help.

    The query router classifies a source-side fault itself; this class is its
    503 (source unreachable or out of capacity, a temporary fault), and an
    unreachable router is the same case for the caller. The subclasses below
    carry the router's 408, 502 and 504 and the agent's own wait timeout. The type
    picks the message: never a rephrase suggestion, and never the source's
    own text (Bug-10520, Bug-7355).
    """


class SourceConfigurationError(SourceUnavailableError):
    """A router 502 whose safe detail proves a missing source object, function
    or permission. The caller should ask an administrator to check it."""


class SourceCancelledError(SourceUnavailableError):
    """Bug-11468: the query did not finish in time.

    The query router answers 504 when the source cancelled the statement or
    it timed out. The question is fine and the source is reachable, so the
    caller shows a short timeout message, not an unavailable-source one.
    """


class RouterWaitTimeoutError(SourceUnavailableError):
    """Bug-11729: the agent stopped waiting for the router's answer. Nothing
    confirms the query was stopped, so its state is unknown; only the
    router's 504 means a cancelled query."""


class RouterQueryTimeoutError(SourceUnavailableError):
    """The router reported HTTP 408 for its query timeout. This is distinct
    from the agent's wait deadline and does not confirm source cancellation."""


# Router statuses for a source-side fault, not a plan the user can fix
# (query-router api/routes.py QueryTimeoutError; error_sanitizer CLIENT_STATUS).
ROUTER_QUERY_TIMEOUT_STATUS = 408
SOURCE_CONFIGURATION_STATUS = 502
SOURCE_UNAVAILABLE_STATUS = 503
SOURCE_CANCELLED_STATUS = 504


# The fixed answer to a row-security deny-all wherever no narrator explains it.
ROW_SECURITY_DENIED_MESSAGE = (
    "Row-level security denies you access to every row of this model, "
    "so no result can be produced. This is a permissions restriction, "
    "not an absence of data."
)


class RowSecurityDeniedQueryError(QueryExecutionError):
    """Bug-8453 / R2 finding B2 — row security denied the caller EVERY row.

    Raised by the ``execute_query`` chokepoint itself rather than left to each
    caller to notice. There are three call sites (direct query, compound step,
    recipe step) and only the direct one rendered the denial; the other two
    consumed the result as data. A deny-all rewrites the query to
    ``... WHERE 0 = 1``, over which ``COUNT(*)`` still returns a row containing
    **0**, so a denied step fed a real-looking zero into a combine expression
    and the agent narrated e.g. "you had 0 orders this period" -- an
    authoritative false statement about the business, the exact defect
    Bug-8453 set out to remove from the direct path.

    Subclasses ``QueryExecutionError`` deliberately: both other call sites
    already catch that and REFUSE, so they inherit fail-closed behaviour rather
    than needing to remember it, and so does any future caller. A caller that
    genuinely renders the denial (the direct path, which has narration for it)
    opts out with ``allow_row_security_denial=True``.
    """


class ModelNotAllowListedError(QueryExecutionError):
    """F-023-07 — the tool call targets a model outside the project
    agent's allow-list. Raised by the single execution chokepoint so the
    direct query branch, compound steps, and recipe steps are all
    enforced at the same point."""


def _is_known_source_configuration_detail(detail: str) -> bool:
    """Recognise only router 502 faults with a proven permanent source cause."""
    return any(detail.startswith(CLIENT_MESSAGES[fault]) for fault in (
        SourceFault.OBJECT_MISSING,
        SourceFault.FUNCTION_MISSING,
        SourceFault.PERMISSION_DENIED,
    ))


def _extract_router_error_detail(resp: httpx.Response) -> str:
    try:
        payload = resp.json()
    except ValueError:
        return resp.text
    if not isinstance(payload, dict):
        return resp.text
    detail = payload.get("detail")
    if isinstance(detail, dict):
        message = detail.get("message") or detail.get("detail")
        if isinstance(message, str) and message:
            return message
    if isinstance(detail, str) and detail:
        return detail
    return resp.text


def _public_router_refusal_message(resp: httpx.Response) -> str:
    """Relay only the router's structured public 403 message to the caller."""
    fallback = "The query router refused that request."
    try:
        payload = resp.json()
    except ValueError:
        return fallback
    if not isinstance(payload, dict):
        return fallback
    detail = payload.get("detail")
    if isinstance(detail, dict):
        detail = detail.get("message")
    return detail.strip() if isinstance(detail, str) and detail.strip() else fallback


def _router_plan_refusal_reason(resp: httpx.Response) -> tuple[str, str | None] | None:
    """The router's own reason for declining a plan, or None when it gave none.

    Only a 422 with the router's structured body counts: a message written
    for the caller, with its error type. Anything else stays an ordinary
    rejected query.
    """
    if resp.status_code != 422:
        return None
    try:
        payload = resp.json()
    except ValueError:
        return None
    detail = payload.get("detail") if isinstance(payload, dict) else None
    if not isinstance(detail, dict):
        return None
    message = detail.get("message")
    if not isinstance(message, str) or not message.strip():
        return None
    error_type = detail.get("error_type")
    return message.strip(), error_type if isinstance(error_type, str) else None


@dataclass(frozen=True)
class PersonaFieldScope:
    """Effective allowed semantic field names for one model under the
    conversation's project persona (already widened to the full model
    lists when the persona's include lists are empty)."""

    measures: frozenset[str]
    dimensions: frozenset[str]


def enforce_execution_scope(
    call: QueryToolCall,
    *,
    allowed_model_ids: Collection[UUID],
) -> UUID:
    """Keep queries within the project agent's model allow-list.

    The query router binds fields under the caller's persona.
    """
    try:
        model_uuid = UUID(call.model_id)
    except ValueError as exc:
        raise QueryExecutionError(
            f"Invalid model_id from LLM: {call.model_id!r}"
        ) from exc
    if model_uuid not in set(allowed_model_ids):
        raise ModelNotAllowListedError(
            f"Model {call.model_id} is not allow-listed for this project's agent."
        )
    return model_uuid


def _aggregate_column(name: str, aggregation: str) -> str:
    """Use the typed aggregation owner while preserving other default forms."""
    fraction = quantile_suffix_to_fraction(aggregation.casefold())
    if fraction is not None:
        return FUNCTIONS["percentile"].render((Literal(fraction), FieldRef(name)))
    spec = FUNCTIONS.get(aggregation.casefold())
    if spec is not None and spec.is_aggregate:
        return spec.render((FieldRef(name),))
    return f"{aggregation}({_quote_ident(name)})"


def _filter_to_sql(
    f: dict[str, Any], *, agg_wrap: str | None = None, clause: str = "where"
) -> str:
    validate_flat_filter(f, clause)
    name, op, val = f["name"], f["op"], f.get("value")
    col = _quote_ident(name)
    if agg_wrap:
        col = _aggregate_column(name, agg_wrap)
    if op == "eq":
        return f"{col} = {_quote_literal(val)}"
    if op == "neq":
        return f"{col} <> {_quote_literal(val)}"
    if op in ("gt", "gte", "lt", "lte"):
        symbol = {"gt": ">", "gte": ">=", "lt": "<", "lte": "<="}[op]
        return f"{col} {symbol} {_quote_literal(val)}"
    if op == "in":
        items = ", ".join(_quote_literal(v) for v in val)
        return f"{col} IN ({items})"
    if op == "between":
        lo, hi = val
        return f"{col} BETWEEN {_quote_literal(lo)} AND {_quote_literal(hi)}"
    if op == "like":
        return f"{col} LIKE {_quote_literal(val)}"
    if op == "is_null":
        return f"{col} IS NULL"
    if op == "is_not_null":
        return f"{col} IS NOT NULL"
    raise ToolCallParseError(f"Cannot render filter operator {op!r}.")


_GRAIN_TIMESTAMP_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2})(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?$"
)


def _period_label(unit: str, value: Any) -> Any:
    """Render one DATE_TRUNC result as the period it stands for."""
    if not isinstance(value, str):
        return value
    match = _GRAIN_TIMESTAMP_RE.match(value.strip())
    if not match:
        return value
    year, month, day, hour, minute = match.groups()
    if unit == "year":
        return year
    if unit == "quarter":
        return f"{year}Q{(int(month) - 1) // 3 + 1}"
    if unit == "month":
        return f"{year}-{month}"
    if unit in ("week", "day"):
        return f"{year}-{month}-{day}"
    if unit == "hour":
        return f"{year}-{month}-{day} {hour or '00'}:00"
    return value


def format_grained_dimension_values(
    call: QueryToolCall,
    rows: list[dict[str, Any]],
    disclosures: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Bug-10066: a DATE_TRUNC grouping comes back from the source as a full
    timestamp ("2025-09-01T00:00:00Z" for September). Every consumer -- the
    pane chart and table, the Excel chart and table, the narration facts --
    then shows a timestamp on an axis of months. Replace the value with the
    period it denotes ("2025-09", "2025", "2025Q3", "2025-09-15") right where
    the rows enter the agent, so all surfaces agree. Only grain-shorthand /
    ``date_trunc`` dimensions are touched; bare columns are never rewritten.
    """
    units: dict[str, str] = {}
    for ref in (call.dimension_refs or []):
        node = getattr(ref, "node", None)
        if ref.is_bare or getattr(node, "fn", None) != "date_trunc":
            continue
        args = getattr(node, "args", ())
        unit = getattr(args[0], "value", None) if args else None
        if isinstance(unit, str):
            units[ref.alias] = unit.lower()
    if not units:
        return rows
    formatted: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            formatted.append(row)
            continue
        updated = dict(row)
        for alias, unit in units.items():
            if alias in updated:
                label = _period_label(unit, updated[alias])
                if label != updated[alias] and disclosures is not None:
                    note = presentation_rule([alias], unit.title())
                    if note not in disclosures:
                        disclosures.append(note)
                updated[alias] = label
        formatted.append(updated)
    return formatted


def query_output_fields(
    call: QueryToolCall, columns: Collection[str] | None,
) -> dict[str, tuple[str, str]]:
    """Output alias to (field kind, model field name) for unchanged projections.

    Follow direct column references across the outer SELECT. A computation
    breaks lineage even when its alias matches a declared model field.
    """
    dimensions = call.dimension_refs or []
    projections = call.projection_refs or []
    aliases = Counter([ref.alias for ref in (*dimensions, *projections)] + call.measures)
    fields = {
        ref.alias: ("dimension", ref.node.name)
        for ref in dimensions if isinstance(ref.node, FieldRef) and aliases[ref.alias] == 1
    }
    fields.update({
        name: ("measure", name) for name in call.measures if aliases[name] == 1
    })
    if call.outer is not None:
        aliases = Counter(call.outer.aliases)
        fields = {
            ref.alias: fields[ref.node.name]
            for ref in (*call.outer.dimension_refs, *call.outer.projection_refs)
            if isinstance(ref.node, FieldRef) and ref.node.name in fields and aliases[ref.alias] == 1
        }
    return {alias: field for alias, field in fields.items() if columns is None or alias in columns}


def _is_semi_additive(behavior: object) -> bool:
    """A measure whose model defines how it rolls up over time (a balance)."""
    return behavior is not None and str(behavior).strip().lower() not in {"", "none"}


def _uses_model_defined_value(measure: Any) -> bool:
    if isinstance(measure, Mapping):
        behavior = measure.get("semi_additive_behavior")
    else:
        behavior = measure.semi_additive_behavior
    return is_calculated(measure) or is_time_variant(measure) or _is_semi_additive(behavior)


def _refuse_untrue_overall_average(call: QueryToolCall, measures: Iterable[Any]) -> None:
    """overall_avg is SUM over COUNT of the measure's rows. That is the average
    only for a plain measure declared as a sum or an average: a count, a
    distinct count, a balance or a calculated value has no such rows."""
    asked = set().union(*(overall_avg_fields(p.node) for p in call.projection_refs or []))
    if not asked:
        return
    for measure in measures:
        name, agg = (
            (measure.get("name"), measure.get("default_agg")) if isinstance(measure, Mapping)
            else (measure.name, measure.default_agg)
        )
        if ((agg or "sum").lower() in {"sum", "avg"}
                and not _uses_model_defined_value(measure) and not is_composite(measure)):
            asked.discard(name)
    if asked:
        names = ", ".join(sorted(asked))
        raise RouterPlanRefusalError(
            f"overall_avg is not defined for {names}",
            public_message=OVERALL_AVERAGE_MESSAGE, error_type=None,
            planner_reason=_FEEDBACK["overall_avg_measure"].format(fields=names),
        )


def build_sql(
    model_slug: str,
    call: QueryToolCall,
    measure_aggs: dict[str, str] | None = None,
    time_dimensions: Collection[str] | None = None,
    direct_measures: Collection[str] | None = None,
    *,
    sql_row_limit: int | None = None,
) -> str:
    # Bug-5349 — dimensions render from typed refs. A bare dimension renders
    # exactly as before (``"col"`` with no alias) so legacy SQL is byte-for-byte
    # identical; a grained/expression dimension renders its PG-canonical
    # function with a deterministic alias (e.g.
    # ``DATE_TRUNC('month', "business_date") AS "business_date_month"``).
    dim_refs = call.dimension_refs or []
    select_parts: list[str] = [ref.render_select() for ref in dim_refs]
    direct = set(direct_measures or ())
    for m in call.measures:
        if m in direct:
            # The router evaluates the published calculation at the report grain.
            select_parts.append(_quote_ident(m))
        else:
            agg = (measure_aggs or {}).get(m, "SUM").upper()
            expression = _aggregate_column(m, agg)
            select_parts.append(f"{expression} AS {_quote_ident(m)}")
    # Bug-5349 Phase 3 — computed projection columns (CASE / arithmetic /
    # CONCAT / ROUND(SUM(..)) ...). Rendered after the bare measures so legacy
    # SELECT order is unchanged when no projection is present.
    for proj in (getattr(call, "projection_refs", None) or []):
        select_parts.append(
            replace(proj, node=windows_at_grain(proj.node, dim_refs)).render_select()
        )
    if not select_parts:
        select_parts = ["*"]

    sql = f"SELECT {', '.join(select_parts)} FROM {_quote_ident(model_slug)}"

    where_preds = [_filter_to_sql(f) for f in call.where]
    # Bug-5349 Phase 2 — structured predicates (function-on-column,
    # column-to-column, OR/NOT) render from the typed AST. These were validated
    # at parse time (R3 fail-closed there), so render() never returns None.
    for ref in (getattr(call, "where_refs", None) or []):
        where_preds.append(ref.render())
    if where_preds:
        sql += " WHERE " + " AND ".join(where_preds)

    if dim_refs:
        # GROUP BY repeats the expression (not the alias) so the query-router
        # parser flags it as function grain and routes via the passthrough/
        # source path (binder.has_function_grain).
        sql += " GROUP BY " + ", ".join(ref.render_group_by() for ref in dim_refs)
    elif direct & set(call.measures):
        # A measure selected by name is a total only under an explicit empty
        # grouping; without it the router would return detail rows.
        sql += " GROUP BY ()"

    having_preds: list[str] = []
    for h in call.having:
        h_name = plan_field_name(h, "having")
        # Test the same model-defined group value displayed by the projection.
        if h_name in direct:
            agg = None
        else:
            agg = (measure_aggs or {}).get(h_name, "SUM").upper()
        having_preds.append(_filter_to_sql(h, agg_wrap=agg, clause="having"))
    # Bug-5349 Phase 3 — structured HAVING predicates (ratio-of-aggregates,
    # computed aggregate expressions, OR).
    for ref in (getattr(call, "having_refs", None) or []):
        having_preds.append(ref.render())
    if having_preds:
        sql += " HAVING " + " AND ".join(having_preds)

    if getattr(call, "outer", None) is not None or getattr(call, "result_filter", None):
        return _wrap_result_levels(
            sql, call, time_dimensions, sql_row_limit=sql_row_limit,
        )

    if call.sort:
        order_parts = []
        selected_aliases = {ref.alias for ref in dim_refs} | set(call.measures)
        metric_aliases = _ranking_metric_aliases(call)
        for s in call.sort:
            name = plan_field_name(s, "sort")
            direction = s.get("direction", "desc").upper()
            # Bug-10063: a plan may sort by the BASE column of a grained or
            # expression dimension (sort "business_date" while grouping by
            # {"name": "business_date", "grain": "month"}). That column is not
            # in GROUP BY, so PostgreSQL rejects the whole query ("must appear
            # in the GROUP BY clause"). Order by the derived dimension(s)
            # instead -- the same expression GROUP BY uses -- in selection
            # order, which keeps the chronological intent.
            derived = [
                ref for ref in dim_refs
                if not ref.is_bare and name in ref.base_fields
            ] if name not in selected_aliases else []
            if derived:
                order_parts.extend(ref.render_order_by(direction) for ref in derived)
            else:
                null_policy = " NULLS LAST" if name in metric_aliases else ""
                order_parts.append(f"{_quote_ident(name)} {direction}{null_policy}")
        if order_parts:
            sql += " ORDER BY " + ", ".join(order_parts)
    elif dim_refs:
        # Default chronological/lexical order. Bare dims order by the quoted
        # name (byte-for-byte with legacy); expression dims order by the same
        # expression used in GROUP BY.
        sql += " ORDER BY " + ", ".join(
            ref.render_order_by("ASC") for ref in dim_refs
        )

    # Over-fetch one row beyond the cap (M-001) so execute_query can PROVE
    # truncation: rows beyond the cap mean more data exists; exactly the cap
    # means the result is complete. The sentinel row is trimmed before return.
    # Bug-10833: ranking WITH TIES may pass a larger sql_row_limit.
    row_limit = (
        sql_row_limit
        if sql_row_limit is not None
        else effective_limit(call, time_dimensions) + 1
    )
    sql += f" LIMIT {row_limit}"
    return sql


def _wrap_result_levels(
    inner_sql: str,
    call: QueryToolCall,
    time_dimensions: Collection[str] | None,
    *,
    sql_row_limit: int | None = None,
) -> str:
    """QT-B — layer derived levels ON TOP of the governed persona query (SQL
    generation rule 4): an ``outer`` second aggregation over its output
    columns and/or a ``result_filter`` on window results (top N per group,
    Pareto cut, outliers). Every field reference above the inner query is one
    of its output columns, validated at parse time; ordering uses output
    aliases because the derived levels expose no model fields."""
    outer = getattr(call, "outer", None)
    sql = inner_sql
    if outer is not None:
        select_parts = [ref.render_select() for ref in outer.dimension_refs]
        select_parts += [proj.render_select() for proj in outer.projection_refs]
        sql = f"SELECT {', '.join(select_parts)} FROM ({inner_sql}) AS \"base\""
        if outer.dimension_refs and outer.aggregates:
            sql += " GROUP BY " + ", ".join(
                ref.render_group_by() for ref in outer.dimension_refs
            )
        columns = outer.aliases
        default_order = [ref.alias for ref in outer.dimension_refs]
    else:
        dim_refs = call.dimension_refs or []
        columns = [ref.alias for ref in dim_refs] + list(call.measures) + [
            proj.alias for proj in (call.projection_refs or [])
        ]
        default_order = [ref.alias for ref in dim_refs]
    if call.result_filter:
        preds = [_filter_to_sql(f, clause="result_filter") for f in call.result_filter]
        sql = (
            f"SELECT {', '.join(_quote_ident(c) for c in columns)} "
            f"FROM ({sql}) AS \"ranked\" WHERE {' AND '.join(preds)}"
        )
    metric_aliases = _ranking_metric_aliases(call)
    order_parts = [
        f"{_quote_ident(plan_field_name(s, 'sort'))} {s.get('direction', 'desc').upper()}"
        + (" NULLS LAST" if s['name'] in metric_aliases else "")
        for s in call.sort
    ] or [f"{_quote_ident(name)} ASC" for name in default_order]
    if order_parts:
        sql += " ORDER BY " + ", ".join(order_parts)
    row_limit = (
        sql_row_limit
        if sql_row_limit is not None
        else effective_limit(call, time_dimensions) + 1
    )
    sql += f" LIMIT {row_limit}"
    return sql


async def execute_query(
    db: AsyncSession,
    call: QueryToolCall,
    jwt_token: str,
    *,
    allowed_model_ids: Collection[UUID],
    allow_row_security_denial: bool = False,
    model_personas: Mapping[str, str] | None = None,
    model_fact_groups: Mapping[str, str] | None = None,
) -> QueryExecution:
    # Enforce the project model allow-list; the router owns field visibility.
    model_uuid = enforce_execution_scope(
        call,
        allowed_model_ids=allowed_model_ids,
    )

    model = await db.get(Model, model_uuid)
    if model is None:
        raise QueryExecutionError(f"Model {call.model_id} not found.")

    # FR-01: resolve aggregation defaults from the DEPLOYED snapshot, not the
    # mutable draft. An undeployed edit to a measure's aggregation type must
    # not change Agent answers until the model is redeployed.
    snapshot = await load_deployed_snapshot(
        db, model, family="measures", error_cls=QueryExecutionError,
    )
    if snapshot is not None:
        _refuse_untrue_overall_average(call, snapshot.get("measures") or [])
        measure_aggs = {
            str(m.get("name", "")): (m.get("default_agg") or "sum").upper()
            for m in (snapshot.get("measures") or [])
            if m.get("name")
        }
        direct_measures = frozenset(
            str(m.get("name", ""))
            for m in (snapshot.get("measures") or [])
            if m.get("name") and _uses_model_defined_value(m)
        )
        time_dimensions = frozenset(
            str(d.get("name", ""))
            for d in (snapshot.get("dimensions") or [])
            if d.get("name") and d.get("is_time_dim") and not d.get("is_invalid")
        )
    else:
        # Undeployed model: fall back to live ORM rows.
        meas_result = await db.execute(
            select(
                Measure.name, Measure.default_agg, Measure.variant_kind,
                Measure.semi_additive_behavior, Measure.measure_type,
            )
            .where(Measure.model_id == model_uuid)
        )
        measure_rows = meas_result.all()
        _refuse_untrue_overall_average(call, measure_rows)
        measure_aggs = {
            measure.name: (measure.default_agg or "sum").upper()
            for measure in measure_rows
        }
        direct_measures = frozenset(
            str(measure.name) for measure in measure_rows
            if measure.name and _uses_model_defined_value(measure)
        )
        time_result = await db.execute(
            select(Dimension.name).where(
                Dimension.model_id == model_uuid,
                Dimension.is_time_dim.is_(True),
                Dimension.is_invalid.is_(False),
            )
        )
        time_dimensions = frozenset(
            str(row[0]) for row in time_result.all() if row and row[0]
        )

    _applied_limit = effective_limit(call, time_dimensions)
    ranking_metric = _ranking_sort_metric(call)
    # Bug-10833: measure-ranked top-N starts with the ordinary cap+1 sentinel
    # and expands while the boundary value is still tied.
    fetch_limit = _applied_limit + 1
    url = f"{settings.QUERY_ROUTER_URL}/api/v1/execute"
    selected_persona = (model_personas or {}).get(str(model_uuid))
    other_choices = {
        str(mid): str(pid) for mid, pid in (model_personas or {}).items()
        if pid and str(mid) != str(model_uuid)
    }
    headers = {"Authorization": f"Bearer {jwt_token}", **internal_request_headers()} if jwt_token else {}

    sql = ""
    data: dict[str, Any] = {}
    rows: list = []
    has_more = False
    tie_at_boundary = False
    tie_cap_reached = False
    while True:
        sql = build_sql(
            model.slug,
            call,
            measure_aggs,
            time_dimensions,
            direct_measures,
            sql_row_limit=fetch_limit,
        )
        body = {
            "model_id": str(model_uuid),
            "raw_query": sql,
            # protocol stays "jdbc" -- the parser's strict-syntax and GROUP BY
            # enforcement branches key off protocol == "jdbc" (see
            # query-router/src/api/routes.py::_parse); agent-generated SQL is
            # the same dialect and must not skip that strictness. client_kind
            # carries the "agent" observability label instead (matches the
            # headless/plugin client_kind pattern), so QueryLog/metrics can
            # attribute agent-service traffic without weakening parsing.
            "protocol": "jdbc",
            "include_hidden": False,
            "client_kind": "agent",
        }
        if selected_persona:
            body["persona_id"] = selected_persona
        # Bug-10452: composite operands on other models use the conversation's
        # choice for their own model; the router validates every entry.
        if other_choices:
            body["model_personas"] = other_choices
        if (model_fact_groups or {}).get(str(model_uuid)):
            body["fact_group_id"] = model_fact_groups[str(model_uuid)]
        other_groups = {str(mid): str(gid) for mid, gid in (model_fact_groups or {}).items()
                        if gid and str(mid) != str(model_uuid)}
        if other_groups:
            body["model_fact_groups"] = other_groups
        try:
            async with httpx.AsyncClient(
                timeout=settings.AGENT_QUERY_ROUTER_TIMEOUT_SECONDS,
            ) as client:
                resp = await client.post(url, json=body, headers=headers)
        except httpx.ReadTimeout as exc:
            raise RouterWaitTimeoutError(f"No query router answer in time: {exc}") from exc
        except httpx.HTTPError as exc:
            raise SourceUnavailableError(f"Query router unreachable: {exc}") from exc

        if resp.status_code >= 400:
            detail = _extract_router_error_detail(resp)
            logger.warning(
                "Bug-10098: query-router execute returned HTTP %s for model %s: %s",
                resp.status_code, model_uuid, detail,
            )
            if resp.status_code == 403:
                raise RouterRefusalError(_public_router_refusal_message(resp))
            text = f"Query rejected by router (HTTP {resp.status_code}): {detail}"
            reason = _router_plan_refusal_reason(resp)
            if (reason is None and resp.status_code == 422
                    and "neither grouped nor aggregated" in detail.lower()):
                raise RouterPlanRefusalError(
                    text, public_message=UNGROUPED_COLUMN_MESSAGE,
                    error_type=UNGROUPED_COLUMN, planner_reason=detail,
                )
            if reason is not None:
                raise RouterPlanRefusalError(
                    text, public_message=reason[0], error_type=reason[1],
                )
            if resp.status_code == ROUTER_QUERY_TIMEOUT_STATUS:
                raise RouterQueryTimeoutError(text)
            if resp.status_code == SOURCE_CANCELLED_STATUS:
                raise SourceCancelledError(text)
            if resp.status_code == SOURCE_CONFIGURATION_STATUS:
                if _is_known_source_configuration_detail(detail):
                    raise SourceConfigurationError(text)
                # UNKNOWN shares 502 with proven configuration faults. Keep it
                # neutral: HTTP status alone does not establish permanence.
                raise SourceUnavailableError(text)
            if resp.status_code == SOURCE_UNAVAILABLE_STATUS:
                raise SourceUnavailableError(text)
            raise QueryExecutionError(text)

        data = resp.json()
        raw_rows = list(data.get("rows") or [])
        # M-001 — over-fetch proves truncation; Bug-10833 keeps boundary ties.
        rows, has_more, tie_at_boundary, needs_expand = _trim_ranking_overfetch(
            raw_rows,
            _applied_limit,
            sort_metric=ranking_metric,
            fetch_limit=fetch_limit,
        )
        if ranking_metric is None or not needs_expand:
            break
        if fetch_limit >= _RANKING_TIE_FETCH_MAX:
            # Exhausted the expansion budget while still tied — treat as more.
            has_more = True
            tie_cap_reached = True
            logger.info(
                "Bug-10833: ranking tie expansion hit fetch max=%s cap=%s metric=%s",
                fetch_limit, _applied_limit, ranking_metric,
            )
            break
        fetch_limit = min(
            _RANKING_TIE_FETCH_MAX,
            max(fetch_limit * 2, _applied_limit + len(raw_rows) + 1),
        )

    # An explicit limit defines the requested result set (for example, top 10),
    # so rows beyond that boundary are not missing from the answer. Defaulted
    # caps are implementation limits and therefore produce a partial result.
    # Boundary ties are part of the ranking answer. A full unresolved tie
    # fetch is partial because more peers may exist beyond the safety ceiling.
    truncated = _is_semantically_truncated(
        has_more=has_more,
        limit_explicit=bool(getattr(call, "limit_explicit", False)),
        tie_cap_reached=tie_cap_reached,
    )
    ranking_boundary = None
    if ranking_metric is not None:
        boundary_value = None
        boundary_tie_count = None
        if _applied_limit > 0 and len(rows) >= _applied_limit:
            boundary_value = rows[_applied_limit - 1].get(ranking_metric)
            boundary = _sort_metric_value(rows[_applied_limit - 1], ranking_metric)
            boundary_tie_count = sum(
                _sort_metric_value(row, ranking_metric) == boundary for row in rows
            )
            tie_at_boundary = boundary_tie_count > 1
        explicit = bool(getattr(call, "limit_explicit", False))
        ranking_boundary = {
            "sort_metric": ranking_metric,
            "direction": (call.sort[0].get("direction") or "desc").lower(),
            "limit": _applied_limit if explicit else None,
            "limit_explicit": explicit,
            "boundary_value": boundary_value,
            "boundary_tie_count": None if tie_cap_reached else boundary_tie_count,
            "tie_at_boundary": tie_at_boundary,
            "tie_set_complete": not tie_cap_reached,
            "tie_cap_reached": tie_cap_reached,
        }
    presentation_disclosures: list[str] = []
    governed_rows = rows
    rows = format_grained_dimension_values(call, rows, presentation_disclosures)
    governed_members = {
        column: entries[:len(rows)]
        for column, entries in (data.get("result_members") or {}).items()
        if len(entries) == len(raw_rows)
    }
    chart_members = {
        column: [
            {"key": entry["key"], "label": member_caption(row[column])}
            if row.get(column) != raw.get(column) else entry
            for row, raw, entry in zip(rows, governed_rows, entries)
        ]
        for column, entries in governed_members.items()
    }
    # Bug-8453: classify through the shared execute contract, never by testing
    # "rows is empty" (a deny-all rewrites to WHERE 0 = 1, over which COUNT(*)
    # still returns a row containing 0).
    _security_rules = security_rules_from_execute_response(data)
    _denied = row_security_denied_all(_security_rules)
    if _denied and not allow_row_security_denial:
        # Fail closed at the chokepoint (R2 finding B2). Only a caller that can
        # actually TELL the user about the restriction may proceed with a
        # denied execution; everyone else must refuse rather than treat
        # ``WHERE 0 = 1`` output as a measurement.
        raise RowSecurityDeniedQueryError(ROW_SECURITY_DENIED_MESSAGE)
    version = data.get("executed_deployed_version_id")
    epoch = data.get("executed_deploy_epoch")
    identity = (version, epoch) if isinstance(version, str) and version and type(epoch) is int else None
    columns = list(data.get("columns") or [])
    measure_formats = None
    output_measures = data.get("output_measures")
    # An absent projection map permits legacy direct projections. A present
    # but invalid map cannot establish any measure's identity.
    output_measure_ids = None if output_measures is None else {}
    if isinstance(output_measures, dict) and (identity is not None or not output_measures) and all(
        column in columns and isinstance(entry, dict)
        and isinstance(entry.get("measure_id"), str) and entry["measure_id"]
        and isinstance(entry.get("measure_name"), str)
        and "format" in entry and (entry["format"] is None or isinstance(entry["format"], str))
        for column, entry in output_measures.items()
    ):
        output_measure_ids = {output: entry["measure_id"] for output, entry in output_measures.items()}
        mixed_currency = {warning.get("measure") for warning in call.currency_warnings or []}
        measure_formats = {
            output: None if entry["format"] == "currency" and entry["measure_name"] in mixed_currency
            else entry["format"]
            for output, entry in output_measures.items()
        }
    executed_persona = data.get("executed_persona")
    # Only flat WHERE terms describe contributing rows. HAVING selects groups.
    # Structured predicates and second-level aggregates cannot be replayed by drill.
    drill_scope = None
    if identity and isinstance(executed_persona, dict) and "persona_id" in executed_persona:
        drill_scope = {
            "model_id": str(model_uuid), "deployed_version_id": identity[0],
            "persona_id": executed_persona["persona_id"],
            "fact_group_id": data.get("executed_fact_group_id") or body.get("fact_group_id"),
        }
        if not call.where_refs and not call.outer and all(ref.is_bare for ref in call.dimension_refs or ()):
            drill_scope["filters"] = [
                {"dimension": term["name"], "operator": term["op"], "value": term.get("value")}
                for term in call.where
            ]
    return QueryExecution(
        sql=sql,
        columns=columns,
        rows=rows,
        governed_rows=governed_rows,
        chart_members=chart_members,
        governed_members=governed_members,
        bound_field_ids=data.get("bound_field_ids"),
        bound_source_columns=data.get("bound_source_columns"),
        rows_returned=len(rows),
        router_rows_returned=len(raw_rows),
        route_type=str(data.get("route_type") or ""),
        routed_sql=data.get("routed_sql") or data.get("rewritten_query"),
        aggregate_id=data.get("aggregate_id"),
        pocket_id=data.get("pocket_id"),
        execution_ms=int(data.get("execution_ms") or 0),
        presentation_disclosures=presentation_disclosures,
        truncated=truncated,
        applied_limit=_applied_limit,
        has_more=has_more,
        security_rules_applied=tuple(sorted(_security_rules)),
        row_security_denied=_denied,
        receipt_id=str(data["receipt_id"]) if data.get("receipt_id") else None,
        tie_at_boundary=tie_at_boundary,
        ranking_boundary=ranking_boundary,
        decimal_columns=data.get("decimal_columns"),
        measure_formats=measure_formats,
        deployment_identity=identity,
        drill_scope=drill_scope,
        column_types=data.get("column_types"),
        column_roles=data.get("column_roles"),
        output_measure_ids=output_measure_ids,
        route_reason=data.get("reason") or None,
        cache_status=data.get("cache_status"),
        cached_parts=data.get("cached_parts") is True,
        freshness=data.get("freshness"),
        persona_defaults_applied=data.get("persona_defaults_applied") is True,
    )
