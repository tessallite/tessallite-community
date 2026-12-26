"""Canonical quantile (percentile) configuration for aggregates.

Single source of truth (D0 decision) for:
- which percentiles the aggregate builder materialises,
- the physical column-name suffix per percentile,
- the fraction -> suffix mapping the query-router uses to route
  MEDIAN / PERCENTILE_CONT / PERCENTILE_DISC queries,
- which dialects produce EXACT vs APPROXIMATE quantile columns.

Used by the optimizer + scheduler DDL generators, the query-router, and the
frontend label (via the API) so all stay consistent.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation

# Confirmed canonical set. This is the FULL set the query-router's recognition
# and fraction<->suffix mapping understand (so existing materialised columns keep
# being recognised for refresh/skip logic and MEDIAN keeps mapping to p50). It is
# NOT the set new aggregates materialise — see ROUTABLE_QUANTILE_PERCENTILES.
QUANTILE_PERCENTILES: list[int] = [1, 5, 10, 25, 50, 75, 90, 95, 99]


def quantile_suffix(pct: int) -> str:
    """Column-name stat suffix for a percentile: 5 -> 'p05', 50 -> 'p50'."""
    return f"p{pct:02d}"


# Canonical stat-type suffixes in order: ['p01','p05',...,'p99'].
QUANTILE_STAT_TYPES: list[str] = [quantile_suffix(p) for p in QUANTILE_PERCENTILES]
_SUFFIX_TO_PCT: dict[str, int] = {quantile_suffix(p): p for p in QUANTILE_PERCENTILES}


# ---------------------------------------------------------------------------
# Bug-5891 (DEC-PERCENTILE, user decision Option B, 2026-07-07): the percentile
# columns that new aggregates actually MATERIALISE, narrowed to the ones SQL
# routing can reach today.
#
# Only MEDIAN (p50) is routable: the query-router maps MEDIAN(col) -> the p50
# column, but does NOT route PERCENTILE_CONT/DISC(other fraction) WITHIN GROUP
# to the matching pNN column. That routing fix needs parsing/sql_parser.py +
# semantic/binder.py changed together (it was attempted once and reverted — see
# docs/execution/execution_issue-registry.md Bug-5891 and F-003-07). Until that
# lands, materialising p01/p05/p10/p25/p75/p90/p95/p99 produces DEAD columns:
# storage + refresh cost with zero acceleration (every non-median percentile
# query falls back to source anyway).
#
# So NEW aggregates materialise only the routable subset below. Existing p90/p95
# columns are left untouched (no deletion / no routing change). This is a
# deliberately reversible block: when the sql_parser/binder routing fix lands,
# restore the full set with the single line
#     ROUTABLE_QUANTILE_PERCENTILES = list(QUANTILE_PERCENTILES)
# and drop this note.
#
# Backfill note for whoever re-enables it: aggregates created during this
# median-only window carry only the p50 coverage row, and scheduler refresh is
# coverage-driven, so they will NOT auto-gain p90/p95/... after the flip. To
# backfill them, toggle include_quantiles off then on (re-registers the full
# coverage set) or rebuild the aggregate, so the next refresh materialises the
# restored columns.
ROUTABLE_QUANTILE_PERCENTILES: list[int] = [50]
ROUTABLE_QUANTILE_STAT_TYPES: list[str] = [
    quantile_suffix(p) for p in ROUTABLE_QUANTILE_PERCENTILES
]


def is_routable_quantile_percentile(pct: int) -> bool:
    """Whether percentile ``pct`` is one new aggregates should materialise
    (i.e. one SQL routing can currently serve). See ROUTABLE_QUANTILE_PERCENTILES.
    """
    return pct in ROUTABLE_QUANTILE_PERCENTILES


def is_quantile_stat_type(stat_type: str | None) -> bool:
    return (stat_type or "") in _SUFFIX_TO_PCT


# Aggregate/function tokens that denote a scalar quantile but are NOT the
# canonical pNN suffix: the legacy ``median`` default_agg synonym (canonicalised
# to p50 at rehydration, but a live/legacy ORM row may still carry the raw
# token) and the sqlglot function keys emitted when a percentile appears in a
# HAVING clause (``median`` / ``percentilecont`` / ``percentiledisc``, with and
# without underscores). Kept here as the single source of truth so the router's
# exactness gate and the matcher's non-additive gate agree (Bug-7779/Bug-7782).
_QUANTILE_ALIAS_TOKENS: frozenset[str] = frozenset(
    {"median", "percentilecont", "percentiledisc", "percentile_cont", "percentile_disc"}
)


def is_quantile_agg_token(token: str | None) -> bool:
    """True when ``token`` denotes a scalar quantile through ANY spelling.

    Covers the canonical pNN suffixes (``p01``..``p99``) AND the non-suffix
    aliases: the legacy ``median`` default_agg synonym and the sqlglot HAVING
    function keys. Use this — never a bare ``is_quantile_stat_type`` — wherever a
    ``default_agg`` value or an aggregate-function name is tested for
    quantile-ness, so a legacy ``median`` row or a HAVING ``MEDIAN()`` cannot slip
    past the exactness/non-additive gates (a wrong-numbers escape).
    """
    t = (token or "").strip().lower()
    return t in _SUFFIX_TO_PCT or t in _QUANTILE_ALIAS_TOKENS


def quantile_suffix_to_percentile(suffix: str | None) -> int | None:
    """Reverse of ``quantile_suffix``: 'p50' -> 50, 'p90' -> 90; None if not a
    canonical quantile suffix. Used by the BigQuery refresh builder to turn an
    existing pNN coverage row back into its ``APPROX_QUANTILES[OFFSET(pct)]``.
    """
    return _SUFFIX_TO_PCT.get(suffix or "")


def fraction_to_quantile_suffix(fraction: Decimal | str | float) -> str | None:
    """Map a PERCENTILE_CONT/DISC fraction (0..1) to a materialised column
    suffix, or None when the fraction is not in the canonical set.
    MEDIAN is fraction 0.5 -> 'p50'.

    The comparison is exact: 0.5000000001 is not the median.
    """
    try:
        value = Decimal(str(fraction).strip())
    except InvalidOperation:
        return None
    return next(
        (quantile_suffix(p) for p in QUANTILE_PERCENTILES if Decimal(p) / 100 == value), None,
    )


def served_quantile_suffix(
    fraction: Decimal | str | None, *, method: str | None, direction: str | None
) -> str | None:
    """The pNN column that answers one written percentile, or None when no
    stored column can.

    A stored column holds the ASCENDING percentile, so a continuous percentile
    read descending is the ascending ``1 - fraction``: ``CONT(0.9) DESC`` reads
    ``p10``. A discrete percentile has no ascending equivalent and keeps its
    fraction; the coverage proof then requires a column of the same direction.
    """
    try:
        value = Decimal(str(fraction).strip())
    except InvalidOperation:
        return None
    if method == "continuous" and direction == "desc":
        value = 1 - value
    return fraction_to_quantile_suffix(value)


def quantile_suffix_to_fraction(suffix: str | None) -> float | None:
    """Reverse of ``fraction_to_quantile_suffix``: 'p50' -> 0.5, 'p01' -> 0.01.

    Returns None when ``suffix`` is not a canonical quantile stat type. Used by
    the source-route SQL renderer to turn the internal pNN marker back into a
    native ``PERCENTILE_CONT(fraction)`` call when a percentile query cannot be
    served from a materialised aggregate column.
    """
    pct = _SUFFIX_TO_PCT.get(suffix or "")
    return None if pct is None else pct / 100.0


def aggregate_sql(aggregation: str | None, expression: str) -> str:
    """Render a measure aggregate over a quoted canonical expression.

    Normalize historical persisted aliases before rendering. A pNN or median
    token identifies a percentile fraction, never a SQL function named PNN;
    emit the exact ordered-set aggregate and let the caller's dialect boundary
    translate it. No approximate substitute is permitted.
    """
    from shared.schemas.domains.dimensions_measures import LEGACY_DEFAULT_AGG_SYNONYMS

    token = (aggregation or "sum").strip().lower()
    token = LEGACY_DEFAULT_AGG_SYNONYMS.get(token, token)
    fraction = quantile_suffix_to_fraction(token)
    if fraction is not None:
        return f"PERCENTILE_CONT({fraction:g}) WITHIN GROUP (ORDER BY {expression})"
    if token == "count_distinct":
        return f"COUNT(DISTINCT {expression})"
    return f"{token.upper()}({expression})"


# Dialects whose quantile columns are EXACT and therefore routable for
# exact-semantics percentile queries.
#
#   - PostgreSQL/Redshift: exact via PERCENTILE_CONT (same- and cross-engine).
#   - Spark: exact via PERCENTILE() for a SAME-ENGINE refresh (Spark source →
#     Spark target). For a CROSS-ENGINE refresh (Spark source → non-Spark
#     target) the SELECT is transpiled and sqlglot rewrites PERCENTILE_CONT to
#     the APPROXIMATE PERCENTILE_APPROX, so the cross-db builders deliberately
#     SKIP Spark quantile materialisation there (no column → routed to source).
#     Spark cross-engine quantiles are therefore unsupported/approximate.
#   - BigQuery: exact PERCENTILE_CONT/DISC exist only as analytic (window)
#     functions; the aggregate build uses APPROX_QUANTILES, so its columns are
#     approximate and gated out of routing (Q9).
#   - F-004-09: Redshift was previously omitted from this set even though the
#     module's own contract (above) and the architecture docs declare its
#     PERCENTILE_CONT exact. The omission silently disabled percentile/MEDIAN
#     routing for every Redshift-source model and made the cross-db builders
#     skip Redshift quantile materialisation. Redshift is a postgres-family
#     engine with exact PERCENTILE_CONT same- and cross-engine, so it belongs
#     here alongside postgres; ``quantile_materialization_is_exact`` already
#     treats any non-Spark exact source as exact for every target.
def quantiles_are_exact(dialect: str | None) -> bool:
    from shared.semantic.materialization_plan import exact_percentiles

    return exact_percentiles(dialect) != "none"


def quantile_materialization_is_exact(
    source_dialect: str | None,
    target_dialect: str | None,
) -> bool:
    """Whether an aggregate's quantile (pNN) columns are EXACT and routable,
    given BOTH the source dialect the aggregation ran in and the target dialect
    the columns were materialised into.

    ``quantiles_are_exact`` looks at the source alone, which is wrong for the
    cross-engine case: Spark produces exact ``PERCENTILE()`` only for a
    SAME-ENGINE refresh (Spark source -> Spark target). For a cross-engine
    refresh the SELECT is transpiled and sqlglot rewrites the exact percentile
    to the APPROXIMATE form, so the cross-db DDL builders deliberately SKIP
    Spark quantile columns — no exact pNN column is materialised, so an exact
    percentile query must NOT route to it. PostgreSQL/Redshift PERCENTILE_CONT
    stays exact same- or cross-engine; BigQuery is always approximate.

    This is the single capability predicate the DDL builders, metadata writers,
    and the query-router percentile gate should share so the three never drift
    (Bug-1007).
    """
    from shared.semantic.materialization_plan import capabilities_of, exact_percentiles

    level = exact_percentiles(source_dialect)
    if level == "any_target":
        # PERCENTILE_CONT is exact regardless of target (postgres family).
        return True
    if level == "same_engine":
        # e.g. Spark: exactness survives only when materialised back into it.
        src, tgt = capabilities_of(source_dialect), capabilities_of(target_dialect)
        return src is not None and src is tgt
    return False


def builds_quantile_columns(
    source_dialect: str | None,
    target_dialect: str | None,
    *,
    cross_db: bool,
) -> bool:
    """Whether an aggregate build or full refresh emits exact pNN columns.

    The one admission gate for the optimizer creator and the scheduler full
    refresh (Bug-7068). The canonical SELECT renders aggregate-form
    ``PERCENTILE_CONT ... WITHIN GROUP``; an engine without exact percentiles
    rejects it (T-SQL) or receives an approximate form, so its build omits the
    optional quantile columns and percentile queries stay on the source.

    A cross-database build transpiles the SELECT to the source engine, where
    only "any_target" engines stay exact (the cross-db column builders skip
    the rest). A same-database build is exact when the engine is.
    """
    from shared.semantic.materialization_plan import exact_percentiles

    if cross_db:
        return exact_percentiles(source_dialect) == "any_target"
    return quantile_materialization_is_exact(source_dialect, target_dialect)


async def builds_optional_quantile_columns(
    source_dialect: str | None,
    target_dialect: str | None,
    *,
    cross_db: bool,
    db,
    model_id,
) -> bool:
    """Admit companions on models that use ordinary exact-grain median routing.

    A model enrolled in proof enforcement waits for certified coverage. Current
    builders cannot certify optional columns, so do not create or rebuild them
    on an enrolled model, including while the system rollout is off. This gate
    does not apply to a measure whose own output is a percentile.
    """
    if not builds_quantile_columns(source_dialect, target_dialect, cross_db=cross_db):
        return False

    from shared.config.resolver import get_setting

    mode = await get_setting(
        "quantile_routing.model_proof_mode", tenant_session=db, model_id=model_id,
    )
    return str(mode).lower() != "enforce"
