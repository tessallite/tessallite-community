"""KPI expression-to-SQL compiler (Phase 3 + Phase 13.b time intelligence).

Compiles a KPI expression AST into a SQL query that the query-router can
execute in a single round-trip.  This replaces the Python-side AST-walking
evaluator for expressions that reference measures, producing semantically
correct SQL that honours aggregation modes, safe division, and NULL handling.

The generated SQL uses semantic names (measure names as column identifiers)
and the model slug as the FROM table. The query router binds the SQL.
KPI evaluation decomposes time functions before invoking this compiler.
"""
from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Literal, Optional

import sqlglot
from sqlglot import exp

from shared.connector_qualify import CONNECTOR_TO_SQLGLOT_DIALECT as _SQLGLOT_DIALECT
from shared.semantic.parameter_placeholders import placeholder_spans

from shared.semantic.kpi_expression import (
    COMPARISON_OPERATORS,
    ASTNode,
    BinaryOp,
    FunctionCall,
    FUNCTION_REGISTRY,
    KPIExpressionError,
    NumberLiteral,
    StringLiteral,
    UnaryMinus,
    parse_kpi_expression,
    same_kpi_expression,
)
# Sentinel indicating the expression cannot be compiled to SQL and must
# fall back to the Python evaluator (e.g., kpi() refs inside time functions).
_COMPILER_UNSUPPORTED = object()


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class CompiledQuery:
    """Result of compiling a KPI expression to SQL."""
    sql: str                         # the full SELECT ... FROM ... query
    select_expr: str                 # just the SELECT expression (no FROM)
    measure_names: list[str]         # measures referenced (for dependency tracking)
    kpi_names: list[str]             # KPIs referenced (for dependency tracking)
    agg_mode: Optional[str]          # detected aggregation mode
    # F-017-22: share_of_total()/rank_over() used outside the grouped share CTE
    # path produce a single-row degenerate window (always 1 / rank 1). The
    # caller treats this as unsupported and fails the value closed.
    has_ungrouped_window: bool = False


@dataclass(frozen=True)
class CompilerContext:
    """Configuration for the compiler."""
    model_slug: str = "Model"
    calc_agg_mode: str = "automatic"
    default_agg: str = "sum"
    # Measure name -> default aggregation function
    measure_aggs: Optional[dict[str, str]] = None
    # Time intelligence context
    time_column: Optional[str] = None
    calendar_type: Optional[str] = None
    fiscal_year_start_month: Optional[int] = None
    # Semi-additive
    at_grain: Optional[str] = None
    non_additive_agg: Optional[str] = None
    carry_forward: bool = False
    # Aggregate-of-aggregate
    inner_agg: Optional[str] = None
    inner_grain: Optional[str] = None
    outer_agg: Optional[str] = None
    # Dialect (canonical is postgresql; transpile for other targets).
    # When SQL goes through the query-router, leave as "postgresql" --
    # the router handles dialect translation downstream.  Set explicitly
    # only for direct-execution or export paths (e.g. XMLA KPI export).
    dialect: str = "postgresql"
    # Business-definition WHERE clause (filter + time window predicates).
    # Inserted into the base FROM scope before grouping/subquery wrapping.
    where_clause: Optional[str] = None
    # Share/rank metadata for grouped scalar queries.
    filter_where_clause: Optional[str] = None
    time_where_clause: Optional[str] = None
    base_expression: Optional[str] = None
    share_type: Optional[str] = None
    share_dimension: Optional[str] = None
    share_n: Optional[int] = None
    # Individual filter predicates (pre-split) for SQL-safe share/rank
    # dimension separation. Avoids re-splitting assembled WHERE on " AND "
    # which corrupts BETWEEN predicates.
    filter_predicate_list: Optional[list[str]] = None
    bind_only: bool = False
    use_bound_calendar: bool = False


# ---------------------------------------------------------------------------
# SQL helpers
# ---------------------------------------------------------------------------

from shared.connector_qualify import safe_ident as _safe_ident


def _inject_where(sql: str, where_clause: str) -> str:
    """Insert a WHERE clause into the innermost FROM scope of a subquery SQL."""
    upper = sql.upper()
    group_idx = upper.find(" GROUP BY")
    if group_idx != -1:
        return sql[:group_idx] + " WHERE " + where_clause + sql[group_idx:]
    order_idx = upper.find(" ORDER BY")
    if order_idx != -1:
        return sql[:order_idx] + " WHERE " + where_clause + sql[order_idx:]
    return sql + " WHERE " + where_clause


# Grain keywords that must be rendered as DATE_TRUNC('<grain>', <col>) rather
# than treated as a literal column name (F-017-21). Anything else is taken as a
# real column name.
#
# ONE owner, imported — not a second copy (L7-R5, the Bug-6574 pattern). The API
# boundary gates ``at_grain`` against this exact set in
# ``_validate_kpi_at_grain``; a private duplicate here would let the validator and
# the compiler drift into disagreeing about which values are grain keywords and
# which are column names, and the compiler's answer decides what the SQL GROUPS
# BY. The import direction is service -> shared: ``shared/`` must never import
# from a service.
from shared.schemas.domains.governance_advanced import (  # noqa: E402
    _KPI_AT_GRAIN_KEYWORDS as _GRAIN_KEYWORDS,
    validate_kpi_reduction_agg,
)


def _wrap_agg(agg: str, expr: str) -> str:
    """Wrap an expression in an aggregation function.

    ``median`` is canonicalised to PostgreSQL's ordered-set form
    ``PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY <expr>)`` — PostgreSQL has no
    ``MEDIAN`` function, so the prior ``MEDIAN(...)`` emission failed at SQL
    (F-017-21). sqlglot transpiles PERCENTILE_CONT to each target dialect.
    """
    agg_upper = agg.upper()
    if agg_upper == "COUNT_DISTINCT":
        return f"COUNT(DISTINCT {expr})"
    if agg_upper == "MEDIAN":
        return f"PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY {expr})"
    return f"{agg_upper}({expr})"


# ---------------------------------------------------------------------------
# Dialect transpilation
# ---------------------------------------------------------------------------


def _transpile_to_dialect(sql: str, dialect: str) -> str:
    """Transpile ANSI canonical SQL to the target dialect.

    The compiler emits ANSI-standard SQL and sqlglot performs the single
    translation step (identifier quoting, function name mapping, syntax
    normalization). There is no per-dialect pre-pass and no per-connector
    branch — SQL-generation rule (1).

    Bug-9482: there used to be one exception, a PostgreSQL ``IGNORE NULLS`` ->
    ``ARRAY_AGG ... FILTER`` rewrite for the carry-forward emission. That rewrite
    produces SQL PostgreSQL rejects in EVERY version (an aggregate inside
    ``FILTER``, and an aggregate ``ORDER BY`` on a window function), so the
    carry-forward emission was rebuilt on a construct that needs no rewrite at
    all — see ``_carry_forward_scope``. Nothing this compiler emits contains
    ``IGNORE NULLS`` any more, so the pre-pass is gone rather than left as
    unreachable wiring that would silently produce unexecutable SQL for the next
    caller that trips it.

    Raises ValueError if transpilation produces empty output (parse failure).
    """
    target = _SQLGLOT_DIALECT.get(dialect)
    if target is None:
        return sql

    # The router accepts canonical PostgreSQL templates, including BETWEEN
    # @range, which only become complete SQL after parameter binding.
    if target == "postgres" and "@" in sql and placeholder_spans(sql, "postgres"):
        return sql

    results = sqlglot.parse(sql, read="postgres")
    if not results or results[0] is None:
        raise ValueError(f"sqlglot produced empty output for dialect '{dialect}'")
    # Model parameters are an unresolved governed-query input. Preserve @name
    # for the query-router owner instead of emitting a connector's $name/:name
    # binding. Only Parameter nodes change; quoted strings remain literals.
    query = results[0].transform(
        lambda node: exp.Var(this=node.sql()) if isinstance(node, exp.Parameter) else node,
    )
    from shared.sqlglot_compat import rewrite_week_to_iso_week

    return rewrite_week_to_iso_week(query, target).sql(dialect=target)


# ---------------------------------------------------------------------------
# Semi-additive SQL builders
# ---------------------------------------------------------------------------

class KPIUnsupportedAggregationError(ValueError):
    """A KPI names a semi-additive reducer this compiler cannot honour.

    Bug-6252 (deep-review finding 2). A DEDICATED type, not a bare ValueError,
    because the only production caller of ``compile_expression``
    (``api/kpis._evaluate_expression_via_sql``) wraps it in
    ``except Exception: return _COMPILER_UNSUPPORTED`` — which routes the KPI to
    the PYTHON evaluator. That evaluator applies no ``at_grain`` bucketing and
    no semi-additive reduction at all, so it serves the plain model-wide SUM:
    the exact silent wrong number this raise exists to prevent, merely produced
    one frame further out (a daily-balance KPI reporting 310 instead of the 90
    closing balance). Callers must let this type past the generic catch and
    fail the KPI closed, the same disposition the sibling
    ``has_ungrouped_window`` check already uses for the same reason.
    """


class KPITimeContextError(KPIUnsupportedAggregationError):
    """A KPI needs a time column this compiler was never given.

    Bug-8573 / Bug-9233 [silent wrong numbers]. Three builders here used to fall
    back to a HARD-CODED column literally named ``date`` when
    ``CompilerContext.time_column`` was unresolved, and ``_build_semi_additive_sql``
    additionally treated any non-keyword ``at_grain`` as a raw column name. Both
    defaults answer a DIFFERENT question from the one the modeller asked:

      * ``"date"`` is not the KPI's time dimension. On a model whose fact date is
        ``business_date`` the emitted SQL references a column that does not exist
        (a cryptic source error); on a model that happens to also carry a
        ``date`` column it silently reduces over the WRONG column and returns a
        plausible, wrong number.
      * a raw-column ``at_grain`` makes the inner query group by
        ``(that column, time column)``, so the ``first``/``last`` outer
        ``ORDER BY <time> LIMIT 1`` picks ONE ARBITRARY row from the whole table
        instead of reducing per period.

    Bug-7228 already established the rule for the sibling decomposed-TI path
    ("never fall back to a hardcoded ``date`` column"); this is the same rule
    inside the compiler, so it holds for EVERY writer of ``at_grain`` /
    ``non_additive_agg`` — the REST schemas, project import, the seed importer
    and rows persisted before the Bug-8573 validator landed — not just the two
    Pydantic models that gate the API.

    Subclasses ``KPIUnsupportedAggregationError`` deliberately: every existing
    caller already routes that type to a fail-closed disposition
    (``_GUARD_REFUSED``) rather than to the Python evaluator, so no call site can
    be missed.
    """


def _require_time_column(ctx: CompilerContext, what: str) -> str:
    """Return the quoted time column, or fail closed (Bug-8573 / Bug-9233).

    ``what`` names the construct that needs it, so the log/refusal says which
    part of the KPI definition is unsatisfiable.
    """
    if not ctx.time_column:
        raise KPITimeContextError(
            f"KPI {what} requires a time dimension, but none is bound to this "
            "KPI. Bind the KPI's time dimension (or remove the time-based "
            "reduction). Compiling it against a default column would reduce "
            "over a column that is not this KPI's time dimension and report a "
            "plausible, wrong number."
        )
    return _safe_ident(ctx.time_column)


def _canonical_non_additive_agg(non_additive_agg: str | None) -> str:
    """Canonicalise a persisted ``non_additive_agg`` token, or fail loud.

    Bug-6252 [silent wrong numbers]. The API boundary
    (``_validate_kpi_non_additive_agg``) now gates this field, but rows
    persisted BEFORE that gate — and any writer that bypasses the Pydantic
    layer — can still carry an unrecognised token. This is the read-coercion
    backstop, following the same shape as the measure-enum backstop in
    ``model_snapshot/rehydrator``: a known legacy token maps to its canonical
    form, and anything else raises instead of falling through.

    Failing loud is the correct trade here, not a defensive default. The
    previous ``return SUM(col_expr)`` fallback answered every unknown token by
    SUMMING a column of per-period balances, which is the precise number a
    semi-additive KPI exists to avoid: a daily-balance or inventory-level KPI
    reported the sum of every day's balance rather than the closing/average
    balance, with no error anywhere. A KPI that cannot be compiled correctly
    must not compile at all.
    """
    from shared.schemas.domains.governance_advanced import (
        _KPI_NON_ADDITIVE_AGG_SYNONYMS,
        _KPI_NON_ADDITIVE_AGGS,
    )

    token = str(non_additive_agg or "").strip().lower()
    token = _KPI_NON_ADDITIVE_AGG_SYNONYMS.get(token, token)
    if token not in _KPI_NON_ADDITIVE_AGGS:
        raise KPIUnsupportedAggregationError(
            f"KPI semi-additive aggregation {non_additive_agg!r} is not "
            f"supported. Use one of {sorted(_KPI_NON_ADDITIVE_AGGS)}. "
            "Compiling it would silently SUM the per-period values instead of "
            "reducing them, which reports (for example) the sum of every day's "
            "balance instead of the closing balance."
        )
    return token


def _semi_additive_reducer(ctx: CompilerContext) -> str:
    return _canonical_non_additive_agg(ctx.non_additive_agg or "last")


def _semi_additive_expr(non_additive_agg: str, col_expr: str, time_col: str) -> str:
    """Build a semi-additive aggregation expression.

    For min/max/sum/avg, uses standard aggregate functions (portable).
    For first/last, ``_build_semi_additive_sql`` handles the reduction itself
    with ORDER BY + LIMIT 1 (portable across all dialects via sqlglot) and
    never calls this function.

    The caller has already canonicalised the token via
    ``_canonical_non_additive_agg``, so ``sum`` here is an EXPLICIT choice, not
    a fallback for an unrecognised value (Bug-6252).
    """
    agg = non_additive_agg.lower()
    if agg == "min":
        return f"MIN({col_expr})"
    if agg == "max":
        return f"MAX({col_expr})"
    if agg == "avg":
        return f"AVG({col_expr})"
    if agg == "sum":
        return f"SUM({col_expr})"
    raise ValueError(
        f"Unreachable: uncanonicalised semi-additive aggregation {agg!r} "
        "reached _semi_additive_expr"
    )


def _build_semi_additive_sql(
    select_expr: str, ctx: CompilerContext, where_clause: str | None = None,
) -> str:
    """Wrap a compiled expression in a semi-additive subquery.

    The first and last reductions order the aggregated ``at_grain`` buckets.

    For first/last, uses ORDER BY + LIMIT 1 which is portable across
    all dialects (sqlglot transpiles LIMIT to TOP/FETCH as needed).

    When ``ctx.carry_forward`` is set the per-period rows pass through
    ``_carry_forward_scope`` BEFORE the reduction, so the fill operates on
    per-period values rather than on the aggregate expression (Bug-9482).
    """
    # Bug-8573 / Bug-9233: the time column is REQUIRED here — there is no
    # correct default. See ``KPITimeContextError``.
    time_col = _require_time_column(ctx, "semi-additive reduction")
    raw_grain = ctx.at_grain
    if raw_grain is None:
        # Documented default for a half-configured KPI (non_additive_agg set,
        # at_grain absent): reduce "by date" — i.e. per distinct value of the
        # KPI's OWN time column, not a column named "date".
        grain_expr = time_col
    elif raw_grain.strip().lower() in _GRAIN_KEYWORDS:
        grain_expr = calendar_period_start_sql(
            raw_grain.strip().lower(), time_col,
            calendar_type=ctx.calendar_type,
            fiscal_year_start_month=ctx.fiscal_year_start_month,
            bind_only=ctx.bind_only,
        )
    else:
        # Bug-8573: a non-keyword at_grain used to be emitted as a raw column
        # name. The inner query then grouped by (that column, time column) and
        # the first/last outer ORDER BY ... LIMIT 1 picked ONE ARBITRARY row
        # from the whole table instead of reducing per period. Refuse.
        raise KPITimeContextError(
            f"Invalid KPI at_grain {raw_grain!r}. Must be one of "
            f"{sorted(_GRAIN_KEYWORDS)}. A non-keyword value would group the "
            "reduction by that column instead of by period, so first/last "
            "would return one arbitrary row rather than the per-period value."
        )
    # Bug-6252: canonicalise (and reject an unsupported token) BEFORE choosing
    # the SQL shape, so a legacy/free-form value cannot select the generic
    # else-branch below and then be SUMmed by the old fallback.
    agg = _semi_additive_reducer(ctx)

    if agg in ("first", "last"):
        # An undated row cannot open or close a period or seed its carry-forward.
        dated_rows = f"{time_col} IS NOT NULL"
        where_clause = f"({where_clause}) AND {dated_rows}" if where_clause else dated_rows
    where_sql = f" WHERE {where_clause}" if where_clause else ""

    if agg != "sum":
        inner_sql = (
            f"SELECT {grain_expr} AS grain_key, {select_expr} AS inner_val "
            f"FROM {_safe_ident(ctx.model_slug)}{where_sql} "
            f"GROUP BY {grain_expr}"
        )
        fill_order, fill_passthrough = "grain_key", ("grain_key",)
    else:
        inner_sql = (
            f"SELECT {grain_expr} AS grain_key, {select_expr} AS inner_val, {time_col} "
            f"FROM {_safe_ident(ctx.model_slug)}{where_sql} "
            f"GROUP BY {grain_expr}, {time_col}"
        )
        fill_order, fill_passthrough = time_col, ("grain_key", time_col)

    if ctx.carry_forward:
        inner_sql = _carry_forward_scope(
            inner_sql, order_expr=fill_order, passthrough=fill_passthrough,
        )

    if agg in ("first", "last"):
        order_dir = "DESC" if agg == "last" else "ASC"
        return (
            f"SELECT inner_val AS value "
            f"FROM ({inner_sql}) sub "
            f"WHERE inner_val IS NOT NULL "
            f"ORDER BY grain_key {order_dir} "
            f"LIMIT 1"
        )

    # min/max/avg/sum use standard aggregate functions
    agg_expr = _semi_additive_expr(agg, "inner_val", time_col)
    return (
        f"SELECT {agg_expr} AS value "
        f"FROM ({inner_sql}) sub"
    )


# Column names the carry-forward scopes introduce. Local to the generated
# subqueries; never user-visible.
_CARRY_FORWARD_VALUE_COL = "inner_val"
_CARRY_FORWARD_ISLAND_COL = "carry_grp"


def _carry_forward_scope(
    inner_sql: str,
    *,
    order_expr: str,
    value_col: str = _CARRY_FORWARD_VALUE_COL,
    passthrough: tuple[str, ...] = (),
) -> str:
    """Wrap a PER-PERIOD subquery in a carry-forward NULL-fill scope.

    ``inner_sql`` must already be GROUPED — one row per period, exposing
    ``value_col`` plus every column in ``passthrough``. The result is a SELECT
    over it with ``value_col`` gap-filled and every passthrough column intact,
    so the caller's outer reduction is unchanged.

    Bug-9482 [the value never evaluated at all]. The previous design wrapped the
    carry-forward around the AGGREGATE EXPRESSION itself
    (``COALESCE(SUM(x), LAST_VALUE(SUM(x) IGNORE NULLS) OVER (...))``) and left
    the PostgreSQL translation to ``rewrite_ignore_nulls_for_postgresql``. That
    is unexecutable on every PostgreSQL version, for two independent reasons:
    the rewrite copies the aggregate into ``FILTER (WHERE <agg> IS NOT NULL)``
    ("aggregate functions are not allowed in FILTER") and it emits
    ``ARRAY_AGG(x ORDER BY t) ... OVER (...)`` ("aggregate ORDER BY is not
    implemented for window functions"). Both were reproduced on 15.19 and 16.15.
    A carry-forward is a fill ACROSS PERIODS, so it belongs one scope OUT from
    the aggregation, which is also the shape the spec documents
    (architecture_kpis.md, "SQL compilation").

    The fill itself is the portable gaps-and-islands form:

      * ``COUNT(v) OVER (ORDER BY k ROWS UNBOUNDED PRECEDING .. CURRENT ROW)``
        numbers each island — rows sharing a count are the run that begins at
        the last non-NULL value.
      * ``COALESCE(v, MAX(v) OVER (PARTITION BY island))`` takes that value,
        because an island holds exactly one non-NULL row.

    Chosen over a plain ``LAST_VALUE(v) OVER (... 1 PRECEDING)`` (which only
    fills a SINGLE-row gap: two consecutive empty periods leave the second NULL)
    and over ``LAST_VALUE(v IGNORE NULLS)`` (which needs the broken PostgreSQL
    pre-pass above). It is ordinary ANSI SQL, so sqlglot transpiles it to
    postgres / bigquery / snowflake / tsql / spark / redshift with no
    per-connector branch. Leading NULL periods stay NULL — there is nothing
    before them to carry.
    """
    carried = "".join(f", {col}" for col in passthrough)
    island_sql = (
        f"SELECT {value_col}{carried}, "
        f"COUNT({value_col}) OVER (ORDER BY {order_expr} "
        f"ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) "
        f"AS {_CARRY_FORWARD_ISLAND_COL} "
        f"FROM ({inner_sql}) cf_src"
    )
    return (
        f"SELECT COALESCE({value_col}, MAX({value_col}) OVER "
        f"(PARTITION BY {_CARRY_FORWARD_ISLAND_COL})) AS {value_col}{carried} "
        f"FROM ({island_sql}) cf_island"
    )


# ---------------------------------------------------------------------------
# Calendar periods
# ---------------------------------------------------------------------------

_INTERVAL_MAP = {
    "day": "1 day",
    "week": "7 days",
    "month": "1 month",
    "quarter": "3 months",
    "year": "1 year",
}

# n-period interval composition: PostgreSQL has no 'quarter' interval unit
# and 'n week' is normalised to days for uniformity. Each grain maps to
# (unit, multiplier) so "2 quarters" becomes "6 months".
_INTERVAL_UNIT = {
    "day": ("day", 1),
    "week": ("day", 7),
    "month": ("month", 1),
    "quarter": ("month", 3),
    "year": ("year", 1),
}


def interval_literal(n: int, grain: str) -> str:
    """Compose a PostgreSQL-valid interval body for *n* periods of *grain*.

    ``interval_literal(2, "quarter")`` -> ``"6 months"`` (PostgreSQL has no
    quarter interval unit; ``INTERVAL '2 quarter'`` is a syntax error).
    """
    unit, mult = _INTERVAL_UNIT.get(grain, ("month", 1))
    total = n * mult
    return f"{total} {unit}" if total == 1 else f"{total} {unit}s"


class KPIUnsupportedCalendarError(ValueError):
    """Period arithmetic requires calendar levels this KPI cannot address."""


def calendar_period_start_sql(
    grain: str, reference_sql: str = "CURRENT_DATE", *,
    calendar_type: str | None = None, fiscal_year_start_month: int | None = None,
    bind_only: bool = False, fiscal_period: bool = False,
) -> str:
    """The calendar anchor shared by scalar templates and decomposed KPIs."""
    if grain not in _INTERVAL_MAP:
        raise ValueError(f"Unsupported KPI calendar grain: {grain}")
    calendar = calendar_type or (
        "fiscal" if fiscal_year_start_month not in (None, 1) else "standard"
    )
    if calendar == "ambiguous":
        if bind_only:
            return reference_sql
        raise KPIUnsupportedCalendarError("The KPI's time dimension has conflicting calendar rules.")
    if fiscal_period and calendar == "standard":
        # With a standard calendar, fiscal periods start in January.
        calendar, fiscal_year_start_month = "fiscal", None
    if calendar not in ("standard", "fiscal", "iso_week", "iso") or (
        calendar in ("iso_week", "iso") and grain not in ("day", "week")
    ) or (fiscal_period and calendar != "fiscal") or (
        calendar == "fiscal" and grain == "week"
    ):
        # A binder probe retains the date operand without inventing a period.
        if bind_only:
            return reference_sql
        raise KPIUnsupportedCalendarError(
            f"KPI {grain} boundaries require declared {calendar} period levels"
        )
    offset = (fiscal_year_start_month or 1) - 1 if calendar == "fiscal" else 0
    if offset and grain in ("year", "quarter"):
        return (
            f"(DATE_TRUNC('{grain}', ({reference_sql}) - INTERVAL '{offset} months') "
            f"+ INTERVAL '{offset} months')"
        )
    return f"DATE_TRUNC('{grain}', {reference_sql})"


def window_end_anchor_sql(end: str | None, inclusive: bool, reference: str) -> str:
    if end is None:
        return reference
    # Exclusive bounds end at the start of a calendar day. Inclusive
    # timestamps belong to their own bucket, including at midnight.
    return f"({end})" if inclusive else f"({end}) - INTERVAL '1 day'"


def split_dimension_filter(
    filter_clause: str | None,
    dim_col: str,
    predicate_list: list[str] | None = None,
) -> tuple[str | None, str | None]:
    """Separate member predicates on a grouped dimension from the other filters.

    Returns (peer_set_filter, member_filter) where member_filter contains
    only predicates on the share dimension column, and peer_set_filter
    contains everything else. This ensures the full peer set is preserved
    in the grouped CTE and the member filter selects from the ranked result.

    When ``predicate_list`` is provided (individual predicates before
    joining), each predicate is classified as a whole unit — this avoids
    corrupting BETWEEN predicates whose internal ``AND`` would be split
    by a naive string split on ``" AND "``.
    """
    if predicate_list:
        parts = predicate_list
    elif filter_clause:
        condition = sqlglot.parse_one(filter_clause, read="postgres")
        predicates = condition.flatten(unnest=False) if isinstance(condition, exp.And) else [condition]
        parts = [predicate.sql(dialect="postgres") for predicate in predicates]
    else:
        return None, None

    # The filter builder starts every dimension predicate with its identifier.
    # Match that position so a quoted name inside a member value stays intact.
    unquoted = dim_col[1:-1].replace('""', '"')
    prefixes = (f"{dim_col} ", f"{dim_col}=", f"{unquoted} ", f"{unquoted}=")
    peer_parts, member_parts = [], []
    for part in parts:
        (member_parts if part.startswith(prefixes) else peer_parts).append(part)
    peer = " AND ".join(peer_parts) if peer_parts else None
    member = " AND ".join(member_parts) if member_parts else None
    return peer, member


def compile_share_rank_sql(
    base_select_expr: str,
    ctx: CompilerContext,
) -> str | None:
    """Generate grouped scalar SQL for share/rank/top-N KPIs.

    Returns a single scalar value: the share of total, top-N contribution
    percentage, or rank of a specific member within a grouped dimension.

    Filters targeting the share dimension are separated from the peer-set
    WHERE so that the full comparison group is preserved. The member filter
    is applied after ranking/grouping to select the specific member.
    """
    if not ctx.share_type or not ctx.share_dimension:
        return None

    model = _safe_ident(ctx.model_slug)
    dim_col = _safe_ident(ctx.share_dimension)

    peer_filter, member_filter = split_dimension_filter(
        ctx.filter_where_clause, dim_col, ctx.filter_predicate_list,
    )

    where_parts = []
    if peer_filter:
        where_parts.append(peer_filter)
    if ctx.time_where_clause:
        where_parts.append(ctx.time_where_clause)
    where_sql = f" WHERE {' AND '.join(where_parts)}" if where_parts else ""

    member_where = f" WHERE {member_filter}" if member_filter else ""

    if ctx.share_type == "top_n_contribution":
        n = ctx.share_n or 10
        return (
            f"WITH grouped AS ("
            f"SELECT {dim_col}, {base_select_expr} AS dim_value "
            f"FROM {model}{where_sql} GROUP BY {dim_col}"
            f"), total AS ("
            f"SELECT SUM(dim_value) AS grand_total FROM grouped"
            f"), top_ranked AS ("
            f"SELECT dim_value FROM grouped ORDER BY dim_value DESC LIMIT {n}"
            f") SELECT CASE WHEN total.grand_total = 0 OR total.grand_total IS NULL "
            f"THEN NULL ELSE SUM(top_ranked.dim_value) * 1.0 / total.grand_total END AS value "
            f"FROM top_ranked, total GROUP BY total.grand_total"
        )

    if ctx.share_type == "rank":
        # Always return exactly one scalar: best (lowest) rank among matched members.
        return (
            f"WITH grouped AS ("
            f"SELECT {dim_col}, {base_select_expr} AS dim_value "
            f"FROM {model}{where_sql} GROUP BY {dim_col}"
            f"), ranked AS ("
            f"SELECT {dim_col}, RANK() OVER (ORDER BY dim_value DESC) AS rnk "
            f"FROM grouped"
            f") SELECT MIN(rnk) AS value FROM ranked{member_where}"
        )

    # share_of_total: combined share of selected member(s) against grand total.
    if member_filter:
        return (
            f"WITH grouped AS ("
            f"SELECT {dim_col}, {base_select_expr} AS dim_value "
            f"FROM {model}{where_sql} GROUP BY {dim_col}"
            f"), total AS ("
            f"SELECT SUM(dim_value) AS grand_total FROM grouped"
            f") SELECT SUM(grouped.dim_value) * 1.0 / NULLIF(total.grand_total, 0) AS value "
            f"FROM grouped, total{member_where} GROUP BY total.grand_total"
        )
    # No member filter: return largest member's share (market leader share).
    return (
        f"WITH grouped AS ("
        f"SELECT {dim_col}, {base_select_expr} AS dim_value "
        f"FROM {model}{where_sql} GROUP BY {dim_col}"
        f"), total AS ("
        f"SELECT SUM(dim_value) AS grand_total FROM grouped"
        f") SELECT MAX(dim_value) * 1.0 / NULLIF(grand_total, 0) AS value "
        f"FROM grouped, total GROUP BY grand_total"
    )


def _row_outer_agg(ctx: CompilerContext) -> str:
    """Resolve the outer aggregation for row_first / pre_aggregated modes:
    ctx.outer_agg when set, else the context default agg (F-017-24)."""
    return ctx.outer_agg or ctx.default_agg or "sum"


def _build_agg_of_agg_sql(
    select_expr: str, ctx: CompilerContext,
) -> str:
    """Build a nested subquery for aggregate-of-aggregate mode.

    Inner query groups by ``inner_grain`` and applies ``inner_agg``.
    Outer query applies ``outer_agg`` to the inner result.
    """
    # F-017-21: inner_grain may be a grain keyword ("month") OR a real column.
    # A grain keyword must be DATE_TRUNC'd against the model's time column
    # (spec 5.4.3) — treating it as a raw column name produces invalid SQL.
    # Bug-8573 / Bug-9233: a grain keyword (and the no-inner_grain default) both
    # need the KPI's OWN time column; the old ``or "date"`` fallback bucketed the
    # inner aggregate by a column that is not the KPI's time dimension and
    # returned a plausible, wrong number. A non-keyword inner_grain stays a real
    # column name (F-017-21) and needs no time column.
    raw_grain = ctx.inner_grain
    if raw_grain is None or raw_grain.strip().lower() in _GRAIN_KEYWORDS:
        time_col = _require_time_column(ctx, "aggregate-of-aggregate inner grain")
        if raw_grain is None:
            inner_grain_expr = time_col
        else:
            inner_grain_expr = calendar_period_start_sql(
                raw_grain.strip().lower(), time_col,
                calendar_type=ctx.calendar_type if ctx.use_bound_calendar else None,
                fiscal_year_start_month=ctx.fiscal_year_start_month if ctx.use_bound_calendar else None,
                bind_only=ctx.bind_only,
            )
    else:
        inner_grain_expr = _safe_ident(raw_grain)
    inner_select = _wrap_agg(ctx.inner_agg, select_expr)
    outer_select = _wrap_agg(_row_outer_agg(ctx), "inner_val")
    inner_sql = (
        f"SELECT {inner_grain_expr} AS grain_key, {inner_select} AS inner_val "
        f"FROM {_safe_ident(ctx.model_slug)} "
        f"GROUP BY {inner_grain_expr}"
    )
    if ctx.carry_forward:
        # Bug-9482: the fill belongs OUTSIDE the inner aggregation, over the
        # per-bucket values, never inside ``inner_select``.
        inner_sql = _carry_forward_scope(
            inner_sql, order_expr="grain_key", passthrough=("grain_key",),
        )
    return f"SELECT {outer_select} AS value FROM ({inner_sql}) sub"


# ---------------------------------------------------------------------------
# AST-to-SQL compiler
# ---------------------------------------------------------------------------

class _Compiler:
    """Walk a KPI expression AST and emit SQL."""

    def __init__(self, ctx: CompilerContext) -> None:
        self.ctx = ctx
        self.measure_names: list[str] = []
        self.kpi_names: list[str] = []
        # F-017-22: set when share_of_total()/rank_over() is compiled OUTSIDE
        # the builder's grouped CTE path (ctx.share_type unset). A windowed
        # aggregate over a single ungrouped row always yields share 1 / rank 1 —
        # a silently-wrong number. compile_expression returns
        # _COMPILER_UNSUPPORTED in that case so the value fails closed instead.
        self.has_ungrouped_window = False

    def compile_node(self, node: ASTNode) -> str:
        """Compile an AST node to a SQL expression string."""
        if isinstance(node, NumberLiteral):
            return self._compile_number(node)
        if isinstance(node, FunctionCall):
            return self._compile_function(node)
        if isinstance(node, BinaryOp):
            return self._compile_binary(node)
        if isinstance(node, UnaryMinus):
            return self._compile_unary(node)
        if isinstance(node, StringLiteral):
            return self._compile_string(node)
        return "NULL"

    def _compile_number(self, node: NumberLiteral) -> str:
        if node.source_text is not None and Decimal(node.source_text) != Decimal(str(node.value)):
            return node.source_text
        if node.value == int(node.value):
            return str(int(node.value))
        return str(node.value)

    def _compile_string(self, node: StringLiteral) -> str:
        escaped = node.value.replace("'", "''")
        return f"'{escaped}'"

    def _compile_binary(self, node: BinaryOp) -> str:
        left = self.compile_node(node.left)
        right = self.compile_node(node.right)
        # Parenthesize to preserve precedence
        return f"({left} {node.op} {right})"

    def _compile_unary(self, node: UnaryMinus) -> str:
        operand = self.compile_node(node.operand)
        return f"(-{operand})"

    def _compile_function(self, node: FunctionCall) -> str:
        fn = node.name

        # -- Reference functions --
        if fn == "measure":
            return self._compile_measure(node)
        if fn == "kpi":
            return self._compile_kpi_ref(node)
        if fn == "literal":
            if node.args:
                return self.compile_node(node.args[0])
            return "NULL"
        if fn == "dimension":
            return self._compile_dimension(node)

        # -- Safe division --
        if fn in ("safe_div", "safe_ratio"):
            return self._compile_safe_div(node)
        if fn == "div":
            return self._compile_div(node)

        # -- Conditional --
        if fn == "coalesce":
            return self._compile_coalesce(node)
        if fn == "if_then_else":
            return self._compile_if_then_else(node)
        if fn == "sla_condition":
            return self._compile_sla_condition(node)

        # -- Aggregation --
        if fn == "count":
            return self._compile_count(node)
        if fn == "count_distinct":
            return self._compile_count_distinct(node)
        if fn in ("sum", "avg", "min", "max"):
            return self._compile_agg_override(node, fn)

        # -- Windowed analytics --
        if fn == "share_of_total":
            return self._compile_share_of_total(node)
        if fn == "rank_over":
            return self._compile_rank_over(node)

        # -- Arithmetic --
        if fn == "abs":
            return self._compile_abs(node)
        if fn == "round":
            return self._compile_round(node)
        if fn == "min_of":
            return self._compile_min_of(node)
        if fn == "max_of":
            return self._compile_max_of(node)

        function = FUNCTION_REGISTRY.get(fn)
        if function and function.is_time_intelligence:
            raise KPIUnsupportedAggregationError(
                f"Time function {fn!r} requires the KPI period evaluator"
            )

        return "NULL"

    def _compile_measure(self, node: FunctionCall) -> str:
        if not node.args or not isinstance(node.args[0], StringLiteral):
            return "NULL"
        name = node.args[0].value
        if name not in self.measure_names:
            self.measure_names.append(name)

        agg = self.ctx.default_agg
        if self.ctx.measure_aggs and name in self.ctx.measure_aggs:
            agg = self.ctx.measure_aggs[name]

        mode = self.ctx.calc_agg_mode
        # Bug-9480: aggregate-of-aggregate builds its own inner wrap in
        # ``_build_agg_of_agg_sql``. Emitting ``SUM(col)`` here produced
        # nested ``SUM(SUM(col))`` for every mode except row_first /
        # pre_aggregated (including the mode named for the feature).
        if mode in ("row_first", "pre_aggregated") or (
            self.ctx.inner_agg and self.ctx.outer_agg
        ):
            # Row-first / agg-of-agg inner grain: bare column; outer wrap later
            return _safe_ident(name)
        # aggregate_first or automatic: wrap in aggregation
        return _wrap_agg(agg, _safe_ident(name))

    def _compile_kpi_ref(self, node: FunctionCall) -> str:
        """Compile a kpi() reference.

        KPI cross-references are resolved by the evaluation pipeline, not
        SQL.  We emit NULL here; the evaluator substitutes the pre-computed
        value before sending to the query-router.
        """
        if node.args and isinstance(node.args[0], StringLiteral):
            name = node.args[0].value
            if name not in self.kpi_names:
                self.kpi_names.append(name)
        return "NULL"

    def _compile_dimension(self, node: FunctionCall) -> str:
        if not node.args or not isinstance(node.args[0], StringLiteral):
            return "NULL"
        return _safe_ident(node.args[0].value)

    def _compile_count(self, node: FunctionCall) -> str:
        if node.args:
            inner = node.args[0]
            if isinstance(inner, FunctionCall) and inner.name == "measure":
                if inner.args and isinstance(inner.args[0], StringLiteral):
                    name = inner.args[0].value
                    if name not in self.measure_names:
                        self.measure_names.append(name)
                    return f"COUNT({_safe_ident(name)})"
            compiled = self.compile_node(inner)
            return f"COUNT({compiled})"
        return "COUNT(*)"

    def _compile_count_distinct(self, node: FunctionCall) -> str:
        if not node.args:
            return "NULL"
        inner = node.args[0]
        if isinstance(inner, FunctionCall) and inner.name == "measure":
            if inner.args and isinstance(inner.args[0], StringLiteral):
                name = inner.args[0].value
                if name not in self.measure_names:
                    self.measure_names.append(name)
                return f"COUNT(DISTINCT {_safe_ident(name)})"
        compiled = self.compile_node(inner)
        return f"COUNT(DISTINCT {compiled})"

    def _compile_share_of_total(self, node: FunctionCall) -> str:
        if not node.args:
            return "NULL"
        # F-017-22: a plain expression (no grouped share CTE context) makes this
        # window degenerate. Flag it so compile_expression fails closed.
        if not self.ctx.share_type:
            self.has_ungrouped_window = True
        inner = node.args[0]
        if isinstance(inner, FunctionCall) and inner.name == "measure":
            if inner.args and isinstance(inner.args[0], StringLiteral):
                name = inner.args[0].value
                if name not in self.measure_names:
                    self.measure_names.append(name)
                agg = self.ctx.default_agg
                if self.ctx.measure_aggs and name in self.ctx.measure_aggs:
                    agg = self.ctx.measure_aggs[name]
                agg_expr = _wrap_agg(agg, _safe_ident(name))
                return f"CAST({agg_expr} AS FLOAT) / NULLIF(SUM({agg_expr}) OVER (), 0)"
        compiled = self.compile_node(inner)
        return f"CAST({compiled} AS FLOAT) / NULLIF(SUM({compiled}) OVER (), 0)"

    def _compile_rank_over(self, node: FunctionCall) -> str:
        if not node.args:
            return "NULL"
        # F-017-22: see _compile_share_of_total — degenerate outside a grouped
        # share CTE (every row ranks 1).
        if not self.ctx.share_type:
            self.has_ungrouped_window = True
        inner = node.args[0]
        if isinstance(inner, FunctionCall) and inner.name == "measure":
            if inner.args and isinstance(inner.args[0], StringLiteral):
                name = inner.args[0].value
                if name not in self.measure_names:
                    self.measure_names.append(name)
                agg = self.ctx.default_agg
                if self.ctx.measure_aggs and name in self.ctx.measure_aggs:
                    agg = self.ctx.measure_aggs[name]
                agg_expr = _wrap_agg(agg, _safe_ident(name))
                return f"RANK() OVER (ORDER BY {agg_expr} DESC)"
        compiled = self.compile_node(inner)
        return f"RANK() OVER (ORDER BY {compiled} DESC)"

    def _compile_agg_override(self, node: FunctionCall, fn: str) -> str:
        if not node.args:
            return "NULL"
        inner = node.args[0]
        if isinstance(inner, FunctionCall) and inner.name == "measure":
            if inner.args and isinstance(inner.args[0], StringLiteral):
                name = inner.args[0].value
                if name not in self.measure_names:
                    self.measure_names.append(name)
                return f"{fn.upper()}({_safe_ident(name)})"
        compiled_inner = self.compile_node(inner)
        return f"{fn.upper()}({compiled_inner})"

    def _compile_safe_div(self, node: FunctionCall) -> str:
        if len(node.args) < 2:
            return "NULL"
        num = self.compile_node(node.args[0])
        den = self.compile_node(node.args[1])
        return f"CASE WHEN {den} = 0 OR {den} IS NULL THEN NULL ELSE ({num}) * 1.0 / ({den}) END"

    def _compile_div(self, node: FunctionCall) -> str:
        if len(node.args) < 3:
            return "NULL"
        num = self.compile_node(node.args[0])
        den = self.compile_node(node.args[1])
        fallback = self.compile_node(node.args[2])
        return f"CASE WHEN {den} = 0 OR {den} IS NULL THEN {fallback} ELSE ({num}) * 1.0 / ({den}) END"

    def _compile_coalesce(self, node: FunctionCall) -> str:
        if not node.args:
            return "NULL"
        args = ", ".join(self.compile_node(a) for a in node.args)
        return f"COALESCE({args})"

    def _compile_if_then_else(self, node: FunctionCall) -> str:
        if len(node.args) < 3:
            return "NULL"
        condition = node.args[0]
        cond = self.compile_node(condition)
        then_val = self.compile_node(node.args[1])
        else_val = self.compile_node(node.args[2])
        if isinstance(condition, BinaryOp) and condition.op in COMPARISON_OPERATORS:
            return f"CASE WHEN {cond} THEN {then_val} ELSE {else_val} END"
        return f"CASE WHEN ({cond}) <> 0 THEN {then_val} ELSE {else_val} END"

    def _compile_sla_condition(self, node: FunctionCall) -> str:
        """sla_condition(measure_expr, comparator_str, threshold, then_val, else_val)"""
        if len(node.args) < 5:
            return "NULL"
        inner = node.args[0]
        if isinstance(inner, FunctionCall) and inner.name == "measure":
            if inner.args and isinstance(inner.args[0], StringLiteral):
                name = inner.args[0].value
                if name not in self.measure_names:
                    self.measure_names.append(name)
                measure_sql = _safe_ident(name)
            else:
                measure_sql = self.compile_node(inner)
        else:
            measure_sql = self.compile_node(inner)
        if not isinstance(node.args[1], StringLiteral):
            return "NULL"
        comparator = node.args[1].value
        valid_ops = {">", ">=", "<", "<=", "=", "!="}
        if comparator not in valid_ops:
            return "NULL"
        threshold = self.compile_node(node.args[2])
        then_val = self.compile_node(node.args[3])
        else_val = self.compile_node(node.args[4])
        return f"CASE WHEN {measure_sql} {comparator} {threshold} THEN {then_val} ELSE {else_val} END"

    def _compile_abs(self, node: FunctionCall) -> str:
        if not node.args:
            return "NULL"
        val = self.compile_node(node.args[0])
        return f"ABS({val})"

    def _compile_round(self, node: FunctionCall) -> str:
        if len(node.args) < 2:
            return "NULL"
        val = self.compile_node(node.args[0])
        decimals = self.compile_node(node.args[1])
        return f"ROUND({val}, {decimals})"

    def _compile_min_of(self, node: FunctionCall) -> str:
        if len(node.args) < 2:
            return "NULL"
        a = self.compile_node(node.args[0])
        b = self.compile_node(node.args[1])
        return f"LEAST({a}, {b})"

    def _compile_max_of(self, node: FunctionCall) -> str:
        if len(node.args) < 2:
            return "NULL"
        a = self.compile_node(node.args[0])
        b = self.compile_node(node.args[1])
        return f"GREATEST({a}, {b})"

# ---------------------------------------------------------------------------
# Time-intelligence decomposition derivation (wizard/formula path)
# ---------------------------------------------------------------------------
# Business-builder KPIs carry ti_type/ti_grain/ti_n_periods/base_expression
# metadata, which routes evaluation through decomposed simple queries the
# query-router can bind. Wizard and formula-editor KPIs only have the raw
# expression — these helpers derive the same metadata from the parsed AST so
# both paths share one evaluation machine (F-017-01 root cause fix).

# DSL time function -> decomposed ti_type vocabulary.
_TI_FN_TO_DECOMPOSED = {
    "pct_change": "growth_pct",
    "prior_period": "prior_period",
    "moving_avg": "moving_avg",
    "trailing_sum": "trailing_sum",
    "cagr": "cagr",
    "period_to_date": "period_to_date",
    "fiscal_period_to_date": "fiscal_period_to_date",
    "lag": "lag",
    "lead": "lead",
}


@dataclass(frozen=True)
class TIDecomposition:
    """TI metadata derived from a top-level time-intelligence expression."""
    ti_type: str
    ti_grain: Optional[str]
    ti_n_periods: Optional[int]
    base_expression: str
    prior_grain: str | None = None


class KPIUnsupportedPriorPeriodError(ValueError):
    def __init__(self) -> None:
        super().__init__(
            "The prior-period target cannot shift this formula. "
            "Use a single period calculation inside prior_period(), or use a measure as the target."
        )


def ast_to_expression(node: ASTNode) -> str:
    """Serialize an AST subtree back to canonical KPI DSL text."""
    if isinstance(node, NumberLiteral):
        if node.source_text is not None and Decimal(node.source_text) != Decimal(str(node.value)):
            return node.source_text
        if node.value == int(node.value):
            return str(int(node.value))
        return str(node.value)
    if isinstance(node, StringLiteral):
        if '"' in node.value:
            raise ValueError(
                "Cannot serialize string literal containing a double quote"
            )
        return f'"{node.value}"'
    if isinstance(node, FunctionCall):
        args = ", ".join(ast_to_expression(a) for a in node.args)
        return f"{node.name}({args})"
    if isinstance(node, BinaryOp):
        if node.op in COMPARISON_OPERATORS:
            # A comparison is only ever a whole if_then_else condition, which
            # the parser accepts without parentheses.
            return f"{ast_to_expression(node.left)} {node.op} {ast_to_expression(node.right)}"
        return f"({ast_to_expression(node.left)} {node.op} {ast_to_expression(node.right)})"
    if isinstance(node, UnaryMinus):
        return f"(-{ast_to_expression(node.operand)})"
    raise ValueError(f"Cannot serialize AST node {type(node).__name__}")


def _subtree_has_kpi_ref(node: ASTNode) -> bool:
    if isinstance(node, FunctionCall):
        if node.name == "kpi":
            return True
        return any(_subtree_has_kpi_ref(a) for a in node.args)
    if isinstance(node, BinaryOp):
        return _subtree_has_kpi_ref(node.left) or _subtree_has_kpi_ref(node.right)
    if isinstance(node, UnaryMinus):
        return _subtree_has_kpi_ref(node.operand)
    return False


def _iter_period_calculations(node: ASTNode) -> Iterator[FunctionCall]:
    """Yield the period calls that the scalar evaluator would dispatch."""
    if isinstance(node, FunctionCall):
        if node.name in _TI_FN_TO_DECOMPOSED:
            yield node
        else:
            for arg in node.args:
                yield from _iter_period_calculations(arg)
    elif isinstance(node, BinaryOp):
        yield from _iter_period_calculations(node.left)
        yield from _iter_period_calculations(node.right)
    elif isinstance(node, UnaryMinus):
        yield from _iter_period_calculations(node.operand)


def _subtree_has_time_intelligence(node: ASTNode) -> bool:
    return next(_iter_period_calculations(node), None) is not None


def _extract_n_periods(node: FunctionCall) -> Optional[int]:
    """Extract the window-size argument, accepting both ``3`` and ``literal(3)``
    in any post-expression position (the wizard emits ``(expr, grain, literal(n))``,
    the spec documents ``(expr, n, grain)`` — both are honoured)."""
    for arg in node.args[1:]:
        if isinstance(arg, NumberLiteral):
            return int(arg.value)
        if (
            isinstance(arg, FunctionCall)
            and arg.name == "literal"
            and arg.args
            and isinstance(arg.args[0], NumberLiteral)
        ):
            return int(arg.args[0].value)
    return None


def _extract_grain_arg(node: FunctionCall) -> Optional[str]:
    for arg in node.args[1:]:
        if isinstance(arg, StringLiteral):
            return arg.value.lower()
    return None


def derive_ti_decomposition_from_node(node: ASTNode) -> Optional[TIDecomposition]:
    """Derive decomposed-TI metadata from a parsed AST node.

    Returns None when the node is not a time-intelligence function call,
    has no inner expression, or wraps a kpi() reference (which cannot be
    compiled to SQL and stays on the Python evaluation path).
    """
    if not isinstance(node, FunctionCall):
        return None
    ti_type = _TI_FN_TO_DECOMPOSED.get(node.name)
    if ti_type is None or not node.args:
        return None
    inner = node.args[0]
    if _subtree_has_kpi_ref(inner) or _subtree_has_time_intelligence(inner):
        return None
    return TIDecomposition(
        ti_type=ti_type,
        ti_grain="year" if ti_type == "cagr" else _extract_grain_arg(node),
        ti_n_periods=_extract_n_periods(node),
        base_expression=ast_to_expression(inner),
    )


def resolve_ti_decomposition(node: ASTNode) -> TIDecomposition | None:
    """Resolve a direct time calculation or a whole calculation shifted by prior_period."""
    if not isinstance(node, FunctionCall) or node.name not in _TI_FN_TO_DECOMPOSED:
        return None
    decomposition = derive_ti_decomposition_from_node(node)
    if decomposition is not None:
        return decomposition
    if node.name == "prior_period" and node.args and (operand := derive_ti_decomposition_from_node(node.args[0])):
        return replace(operand, prior_grain=_extract_grain_arg(node) or "month")
    raise KPIUnsupportedPriorPeriodError()


def classify_period_expression(node: ASTNode) -> TIDecomposition | Literal["python"] | None:
    """Classify a direct or shifted period, nested periods, or a period-free expression.

    An unsupported period raises even when another period in the same formula can run.
    """
    decomposition = resolve_ti_decomposition(node)
    if decomposition is not None:
        return decomposition
    route: Literal["python"] | None = None
    for period in _iter_period_calculations(node):
        resolve_ti_decomposition(period)
        route = "python"
    return route


def derive_ti_decomposition(expression: str) -> Optional[TIDecomposition]:
    """Derive decomposed-TI metadata from a raw KPI expression string.

    Only a top-level time-intelligence call is decomposable here; nested
    TI (e.g. ``pct_change(...) * 100``) is evaluated by the Python pipeline
    via the provider's time-intelligence hook.
    """
    try:
        ast = parse_kpi_expression(expression)
    except Exception:
        return None
    return derive_ti_decomposition_from_node(ast)


def canonical_guided_period_formula(expression: str | None, definition: dict | None) -> dict:
    """Recover the canonical period formula when the saved expression was generated."""
    definition = definition if isinstance(definition, dict) else {}
    compiled = definition.get("_compiled")
    if not isinstance(compiled, dict) or not compiled.get("expression"):
        return {}
    if not same_kpi_expression(expression, compiled["expression"]):
        return {}
    function = next(
        (fn for fn, kind in _TI_FN_TO_DECOMPOSED.items() if kind == compiled.get("ti_type")),
        None,
    )
    base = compiled.get("base_expression")
    if not function or not base:
        return {}

    formula = definition.get("formula")
    calculation = formula.get("time_calculation") if isinstance(formula, dict) else None
    calculation = calculation if isinstance(calculation, dict) else {}
    grain = compiled.get("ti_grain") or "month"
    periods = compiled.get("ti_n_periods")
    if function == "period_to_date" and calculation.get("period") == "fiscal_ytd":
        function = "fiscal_period_to_date"
    elif function == "prior_period" and calculation.get("type") == "lag":
        function = "lag"
    if function == "cagr":
        canonical = f"cagr({base}, literal({periods or 1}))"
    else:
        window = f", literal({periods})" if periods is not None else ""
        canonical = f'{function}({base}, "{grain}"{window})'
    if same_kpi_expression(expression, canonical) and compiled.get("ti_type") == _TI_FN_TO_DECOMPOSED[function]:
        if function != "cagr" or compiled.get("ti_grain") == "year":
            return {}
    if not (decomposition := derive_ti_decomposition(canonical)):
        return {}
    return {
        "expression": canonical,
        "ti_type": decomposition.ti_type,
        "ti_grain": decomposition.ti_grain,
        "ti_n_periods": decomposition.ti_n_periods,
        "base_expression": decomposition.base_expression,
    }


def effective_kpi_formula(expression: str, guided: dict) -> dict:
    """Select the decomposition used for a saved value or a separate goal."""
    generated = guided.get("expression")
    effective = guided if generated is None or same_kpi_expression(expression, generated) else {}
    if effective.get("ti_type"):
        return effective
    try:
        node = parse_kpi_expression(expression)
    except KPIExpressionError:
        return effective
    derived = resolve_ti_decomposition(node)
    if derived is None:
        return effective
    return {
        **effective,
        "ti_type": derived.ti_type,
        "ti_grain": derived.ti_grain,
        "ti_n_periods": derived.ti_n_periods,
        "base_expression": derived.base_expression,
        "prior_grain": derived.prior_grain,
    }


def outer_reductions(ctx: CompilerContext) -> tuple[str, ...]:
    """Aggregations the compiler applies outside its scalar SELECT expression."""
    if ctx.inner_agg and ctx.outer_agg:
        return ctx.inner_agg.lower(), ctx.outer_agg.lower()
    if ctx.at_grain or ctx.non_additive_agg or ctx.carry_forward:
        agg = _semi_additive_reducer(ctx)
        return () if agg in {"first", "last"} else (agg,)
    return ()


def expression_has_time_intelligence(expression: str) -> bool:
    """True when *expression* contains any time-intelligence function."""
    try:
        ast = parse_kpi_expression(expression)
    except Exception:
        return False
    return _subtree_has_time_intelligence(ast)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def compile_expression(
    expression: str,
    ctx: Optional[CompilerContext] = None,
) -> CompiledQuery:
    """Compile a KPI expression string to a SQL query.

    Parameters
    ----------
    expression : str
        The KPI expression (e.g., ``safe_div(measure("Revenue"), measure("Headcount"))``).
    ctx : CompilerContext | None
        Compiler configuration.  If None, uses defaults.

    Returns
    -------
    CompiledQuery
        The compiled SQL query and metadata.

    Raises
    ------
    ValueError
        If the expression cannot be parsed.
    """
    if ctx is None:
        ctx = CompilerContext()

    try:
        inner_agg = validate_kpi_reduction_agg(ctx.inner_agg)
        outer_agg = validate_kpi_reduction_agg(ctx.outer_agg)
    except ValueError as exc:
        raise KPIUnsupportedAggregationError(str(exc)) from exc
    if (inner_agg, outer_agg) != (ctx.inner_agg, ctx.outer_agg):
        ctx = replace(ctx, inner_agg=inner_agg, outer_agg=outer_agg)
    ast = parse_kpi_expression(expression)
    if (
        ctx.use_bound_calendar and ctx.inner_agg and ctx.outer_agg
        and isinstance(ast, FunctionCall) and ast.name == ctx.inner_agg.lower()
        and len(ast.args) == 1
    ):
        # The guided builder can already wrap its measure in the inner
        # aggregate. The grouped query below applies that aggregate once.
        ast = ast.args[0]
    compiler = _Compiler(ctx)
    select_expr = compiler.compile_node(ast)

    # F-017-24: row_first / pre_aggregated compute a per-row expression and then
    # apply the OUTER aggregation across rows. The outer agg was hard-coded to
    # the context default ("sum"), so the spec's flagship example — average
    # per-product margin (outer_agg=avg) — was inexpressible, and pre_aggregated
    # with measure() emitted a bare un-aggregated column (an arbitrary row).
    # Honour ctx.outer_agg when set, falling back to default_agg.
    outer = _row_outer_agg(ctx)
    if (
        ctx.calc_agg_mode in ("row_first", "pre_aggregated")
        and not (ctx.inner_agg and ctx.outer_agg)  # agg-of-agg builds its own
    ):
        select_expr = _wrap_agg(outer, select_expr)

    # Carry-forward is applied one scope OUT from the aggregation, by each
    # builder that produces per-period rows (``_build_semi_additive_sql``,
    # ``_build_agg_of_agg_sql``) — never around
    # ``select_expr``, which is already an aggregate (Bug-9482). The time column
    # is still required here so the refusal names carry-forward rather than
    # whichever builder happens to consume it.
    if ctx.carry_forward:
        _require_time_column(ctx, "carry-forward NULL fill")

    # Share/rank recompiles ``base_expression`` and
    # never thread carry_forward. Fail closed rather than silently drop the fill.
    if ctx.carry_forward and ctx.share_type:
        raise ValueError(
            "carry_forward cannot be combined with share/rank; refuse rather "
            "than emit a share query that silently drops the fill"
        )
    # Resolve effective WHERE clause for non-subquery paths.
    effective_where = ctx.where_clause
    if not effective_where and (ctx.filter_where_clause or ctx.time_where_clause):
        parts = [p for p in (ctx.filter_where_clause, ctx.time_where_clause) if p]
        effective_where = " AND ".join(parts) if parts else None
    where_suffix = f" WHERE {effective_where}" if effective_where else ""

    # Aggregate-of-aggregate: nested subquery with inner/outer agg.
    # Takes priority over the default single-SELECT path.
    if ctx.inner_agg and ctx.outer_agg:
        sql = _build_agg_of_agg_sql(select_expr, ctx)
        if where_suffix and " FROM " in sql:
            sql = _inject_where(sql, effective_where)
    # Semi-additive: subquery with GROUP BY at_grain.
    #
    # Bug-6252 (deep-review R5 finding 1): dispatch on OR, not AND. Every guard
    # this lane added sits on the FALLBACK path and states the invariant as
    # ``non_additive_agg or at_grain``; this dispatch used ``and``, so a
    # HALF-configured KPI -- one of the two set, which nothing validates against
    # and which the REST API, project import and the agent all accept -- fell
    # straight through to the plain single-SELECT path below and served
    # ``SELECT SUM(balance) FROM model``: 310 for daily balances 100/120/90
    # where the closing balance is 90.
    #
    # Filling the missing half is not a guess: ``_build_semi_additive_sql``
    # already documents and applies its own defaults for exactly this case
    # (``ctx.at_grain or "date"``, ``ctx.non_additive_agg or "last"``), and
    # "last value by date" / "last value per <grain>" is the natural reading of
    # each half on its own. There is no input for which the old ``and`` gave a
    # better answer -- it only ever substituted an un-reduced SUM.
    elif ctx.non_additive_agg or ctx.at_grain:
        sql = _build_semi_additive_sql(select_expr, ctx, effective_where)
    # Share/rank grouped scalar SQL for business-builder KPIs.
    elif ctx.share_type and ctx.share_dimension and ctx.base_expression:
        base_ast = parse_kpi_expression(ctx.base_expression)
        base_compiler = _Compiler(ctx)
        base_select = base_compiler.compile_node(base_ast)
        if ctx.calc_agg_mode in ("row_first", "pre_aggregated"):
            base_select = _wrap_agg(_row_outer_agg(ctx), base_select)
        share_sql = compile_share_rank_sql(base_select, ctx)
        if share_sql:
            sql = share_sql
        else:
            sql = f"SELECT {select_expr} AS value FROM {_safe_ident(ctx.model_slug)}{where_suffix}"
    # Carry-forward with NEITHER semi-additive half set. A gap-fill needs a
    # period series to fill across, and the plain single-aggregate path has one
    # row, so the flag would be inert there. Bug-9482: route it through the same
    # bucketed builder using the half-configuration defaults that builder already
    # documents (bucket by the KPI's OWN time column, reduce with ``last``) —
    # the identical treatment ``at_grain`` alone and ``non_additive_agg`` alone
    # already get since Bug-6252. carry_forward is only ever authored for a
    # balance/level measure, so serving the model-wide SUM instead is the exact
    # wrong number the semi-additive machinery exists to prevent.
    elif ctx.carry_forward:
        sql = _build_semi_additive_sql(select_expr, ctx, effective_where)
    else:
        sql = f"SELECT {select_expr} AS value FROM {_safe_ident(ctx.model_slug)}{where_suffix}"

    # Dialect transpilation
    sql = _transpile_to_dialect(sql, ctx.dialect)

    return CompiledQuery(
        sql=sql,
        select_expr=select_expr,
        measure_names=compiler.measure_names,
        kpi_names=compiler.kpi_names,
        agg_mode=ctx.calc_agg_mode,
        has_ungrouped_window=compiler.has_ungrouped_window,
    )
