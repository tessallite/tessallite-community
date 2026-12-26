"""Canonical dispersion-statistic stat types (STDDEV / VARIANCE).

Single source of truth shared by the optimizer (create), scheduler (refresh),
and query-router (parse / route / rewrite), mirroring ``aggregate_quantiles``
for the percentile family.

These statistics are **not re-aggregatable** (a stddev of stddevs is not the
stddev of the union), so — like percentiles and count_distinct — they route
ONLY at EXACT grain, where the stored column value IS the exact answer.

Unlike percentiles, the four functions are standard SQL with identical names on
PostgreSQL, Spark, and BigQuery and transpile cleanly via sqlglot, so there is
no exact/approximate split and no per-dialect expression table.

Materialisation is OPT-IN per aggregate via ``include_stats`` (the analogue of
``include_quantiles``): a measure is numeric and these columns add cost, so they
are only built when the user asks for them.
"""
from __future__ import annotations

from sqlglot import exp

# Canonical stat types and their physical column suffixes ({measure}__{stat}).
STAT_TYPES: list[str] = ["stddev_pop", "stddev_samp", "var_pop", "var_samp"]
_STAT_SET = frozenset(STAT_TYPES)

# PostgreSQL-canonical SQL templates. Identical function names on Spark and
# BigQuery; the cross-db builders transpile the whole SELECT via sqlglot and the
# names survive unchanged (verified: STDDEV_POP/STDDEV_SAMP/VAR_POP stay as-is,
# VAR_SAMP <-> VARIANCE is an exact alias).
STAT_SQL_TEMPLATES: dict[str, str] = {
    "stddev_pop": "STDDEV_POP({ref})",
    "stddev_samp": "STDDEV_SAMP({ref})",
    "var_pop": "VAR_POP({ref})",
    "var_samp": "VAR_SAMP({ref})",
}

# sqlglot normalises the surface function names to these expression keys; map
# them back to the canonical stat type. Bare STDDEV == sample, bare VARIANCE ==
# sample (PostgreSQL/ANSI semantics), which is what sqlglot emits.
_SQLGLOT_KEY_TO_STAT: dict[str, str] = {
    "stddev": "stddev_samp",
    "stddevsamp": "stddev_samp",
    "stddevpop": "stddev_pop",
    "variance": "var_samp",
    "variancesamp": "var_samp",
    "variancepop": "var_pop",
}


def is_stat_type(stat_type: str | None) -> bool:
    """True for one of the canonical dispersion stat types."""
    return (stat_type or "") in _STAT_SET


def stat_type_for_sqlglot_key(key: str | None) -> str | None:
    """Map a sqlglot aggregate-expression key (e.g. 'stddevpop', 'variance')
    to the canonical stat type, or None when it is not a dispersion stat."""
    return _SQLGLOT_KEY_TO_STAT.get((key or "").lower())


def written_statistic(node: exp.AggFunc) -> tuple[str | None, str]:
    """The (column, statistic) one written aggregate function reads.

    ``STDDEV(x)`` reads ``stddev_samp`` and ``COUNT(DISTINCT x)`` reads
    ``count_distinct``. The column is ``None`` when the argument is not one
    column: ``COUNT(*)``, an expression, or distinct tuples (Bug-6093), which no
    single stored column can answer.
    """
    argument = node.this
    stat = stat_type_for_sqlglot_key(node.key) or node.key.lower()
    if stat == "count" and isinstance(argument, exp.Distinct):
        stat = "count_distinct"
        argument = argument.expressions[0] if len(argument.expressions) == 1 else None
    return (argument.name if isinstance(argument, exp.Column) else None), stat


def is_aggregate_input(node: exp.Expression) -> bool:
    """True when a written aggregate function reads ``node``.

    Bug-10878, Bug-19469: ``PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY m)``
    aggregates ``m``, but the ordering hangs off the ``WithinGroup``, beside the
    aggregate function and not below it.
    """
    ancestor = node.parent
    while ancestor is not None:
        reader = ancestor.this if isinstance(ancestor, exp.WithinGroup) else ancestor
        if isinstance(reader, exp.AggFunc):
            return True
        ancestor = ancestor.parent
    return False


def dispersion_measure_names(measure_cols, *, skip_physical_cols=None):
    """Names with a numeric SUM/AVG layout output, including companions."""
    skip = skip_physical_cols or set()
    return frozenset(
        col.measure_name for col in measure_cols
        if col.physical_col_name not in skip and col.stat_type != "calculated"
        and (col.aggregation_function or col.stat_type or "sum").lower() in ("sum", "avg")
    )


def stat_columns_for_layout(layout, measure_source_ref, *, skip_physical_cols=None):
    """Return ``(alias, sql_expr)`` pairs for the materialised stat columns of
    a resolved aggregate layout.

    Shared by every DDL builder (scheduler + optimizer, all dialects) so the
    column set and naming stay identical. ``measure_source_ref(measure)`` must
    return the dialect-quoted source-column expression. Emitted once per
    measure with a SUM/AVG layout output, including numeric SUM companions
    of MIN/MAX/COUNT measures. Multiple outputs dedupe by measure name.

    ``skip_physical_cols``: physical column names whose rows must be excluded
    entirely — used for variant-measure columns: create-time builders never
    emit stat columns for variants, so refresh must not either (F-009-01
    parity).
    """
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    skip = skip_physical_cols or set()
    eligible = dispersion_measure_names(layout.measure_cols, skip_physical_cols=skip)
    for measure in layout.measure_cols:
        if measure.stat_type == "calculated":
            continue
        if measure.physical_col_name in skip:
            continue
        if measure.measure_name not in eligible or measure.measure_name in seen:
            continue
        seen.add(measure.measure_name)
        ref = measure_source_ref(measure)
        from shared.semantic.grain_resolver import bound_ident
        for stat in STAT_TYPES:
            out.append(
                (
                    bound_ident(f"{measure.measure_name}__{stat}"),
                    STAT_SQL_TEMPLATES[stat].format(ref=ref),
                )
            )
    return out
