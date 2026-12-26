"""Preset tokens and custom numeric presentation patterns for measures."""
from __future__ import annotations

import re
from dataclasses import dataclass

from .locale_codes import currency_format_string

MEASURE_FORMAT_TOKENS: frozenset[str] = frozenset({
    "currency",
    "percent",
    "percent_2dp",
    "integer",
    "decimal_2dp",
    "decimal_0",
    "decimal_1",
    "decimal_3",
    "decimal_4",
    "decimal_5",
    "decimal_6",
})

MEASURE_FORMAT_ERROR = "Choose a preset or enter a supported numeric pattern, such as #,##0.00;(#,##0.00)."


def is_valid_format(token: str | None) -> bool:
    if token is None or token == "":
        return True
    if not isinstance(token, str):
        return False
    return token in MEASURE_FORMAT_TOKENS or custom_measure_format_sections(token) is not None


_FORMAT_LITERAL = r"""\\[^\r\n]|"[^"\r\n]*"|'[^'\r\n]*'"""
_MEASURE_AFFIX = rf"""(?:{_FORMAT_LITERAL}|[^\d#.,;/%‰‱:@'"\\\[\]*_?\r\n])*"""
_MEASURE_PATTERN = re.compile(
    rf"({_MEASURE_AFFIX})((?:#,##0|0),{{0,3}}(?:\.0+)?|\.0+)({_MEASURE_AFFIX})(%{_MEASURE_AFFIX})?",
)
_FORMAT_TOKEN = re.compile(rf"{_FORMAT_LITERAL}|\[[^\]\r\n]*\]|[^;\[\\'\"\r\n]+|;")
_LITERAL_SECTION = re.compile(rf"(?:{_FORMAT_LITERAL})+")


@dataclass(frozen=True)
class MeasureFormatSection:
    prefix: str
    suffix: str = ""
    percent_suffix: str | None = None
    decimal_places: int | None = None
    group_digits: bool = False
    show_leading_zero: bool = True
    scale: int = 0


def spreadsheet_format_sections(pattern: str) -> list[str] | None:
    """Split a spreadsheet pattern without splitting quoted or escaped text."""
    sections = [""]
    end = 0
    for match in _FORMAT_TOKEN.finditer(pattern):
        token = match[0]
        if match.start() != end or re.match(r"\[\s*[<>=]", token):
            return None
        end = match.end()
        if token == ";":
            sections.append("")
        else:
            sections[-1] += token
    return sections if end == len(pattern) and len(sections) <= 4 else None


def _literal_text(fragment: str) -> str:
    return re.sub(_FORMAT_LITERAL, lambda token: token[0][1:] if token[0].startswith("\\") else token[0][1:-1], fragment)


def spreadsheet_format_section(section: str) -> MeasureFormatSection | None:
    """Compile the numeric pattern or literal used by one sign of the value."""
    section = section.strip()
    if _LITERAL_SECTION.fullmatch(section):
        return MeasureFormatSection(prefix=_literal_text(section))
    match = _MEASURE_PATTERN.fullmatch(section)
    if match is None:
        return None
    prefix, core, suffix, percent_suffix = match.groups()
    whole, _, fraction = core.partition(".")
    digits = whole.rstrip(",")
    return MeasureFormatSection(
        prefix=_literal_text(prefix),
        suffix=_literal_text(suffix),
        percent_suffix=_literal_text(percent_suffix[1:]) if percent_suffix else None,
        decimal_places=len(fraction),
        group_digits="," in digits,
        show_leading_zero=bool(whole),
        scale=len(whole) - len(digits),
    )


def custom_measure_format_sections(pattern: str | None) -> list[MeasureFormatSection] | None:
    """Accept only patterns whose numeric sections every display can interpret."""
    if not pattern or len(pattern) > 255 or not pattern.isprintable() or pattern in MEASURE_FORMAT_TOKENS:
        return None
    sections = spreadsheet_format_sections(pattern.strip())
    if not sections or len(sections) > 3:
        return None
    parsed = []
    for index, section in enumerate(sections):
        spec = spreadsheet_format_section(section)
        if spec is None or (spec.decimal_places is None and index == 0):
            return None
        if spec.decimal_places is not None and spec.decimal_places > 20:
            return None
        parsed.append(spec)
    return parsed


def spreadsheet_literal(value: str) -> str:
    return '"' + value.replace('"', '"\\""') + '"' if value else ""


def spreadsheet_number_pattern(places: int, grouping: bool = True, scale: int = 0) -> str:
    whole = ("#,##0" if grouping else "0") + "," * scale
    return whole + ("." + "0" * places if places else "")


def measure_worksheet_format(sections: list[MeasureFormatSection]) -> str:
    """Write compiled measure sections as an Excel worksheet number format."""
    patterns = []
    for section in sections:
        prefix = spreadsheet_literal(section.prefix)
        if section.decimal_places is None:
            patterns.append(prefix)
            continue
        number = spreadsheet_number_pattern(section.decimal_places, section.group_digits, section.scale)
        if not section.show_leading_zero:
            number = number.removeprefix("0")
        suffix = spreadsheet_literal(section.suffix)
        if section.percent_suffix is not None:
            suffix += "%" + spreadsheet_literal(section.percent_suffix)
        patterns.append(prefix + number + suffix)
    return ";".join(patterns)


# Spreadsheet (.NET) pattern -> the token that displays identically. Imported
# models (AtScale, YAML, Cube) and versions saved before the token rule carry
# such patterns (Bug-13300); ``#,##0`` is ``integer`` (``decimal_0`` renders
# alike). A currency pattern has no identical token: it names a fixed symbol,
# while the ``currency`` token renders in the model's own currency, so
# ``"#,##0.00 €"`` on a USD model would show dollars (Bug-13363).


def canonical_format(value: str | None) -> str | None:
    """Return the token for a format value, or None when no token displays it.

    Empty stays empty; a token is returned unchanged; a non-text value has no
    token.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        return None
    if value == "" or value in MEASURE_FORMAT_TOKENS:
        return value
    pattern = value.strip()
    if pattern == MEASURE_FORMAT_TO_MDX["integer"]:
        return "integer"
    for token, mdx in MEASURE_FORMAT_TO_MDX.items():
        if pattern == mdx:
            return token
    return None


# Server-side token -> SSAS/.NET FORMAT_STRING, for XMLA/Excel cell formatting
# (Bug-5432). The Tessallite frontend formats client-side from the token; XMLA
# clients (Excel/Power BI) cannot, so the gateway must translate the token to a
# real format string for MDSCHEMA_MEASURES.DEFAULT_FORMAT_STRING and per-cell
# FORMAT_STRING / FmtValue. Keep aligned with the frontend map
# (frontend/src/api/measureFormat.ts) and the Excel formats in
# shared-ui/src/utils/excelNumberFormats.json.
# ``currency`` is not in this map: its format depends on the model's currency
# (Bug-7189 / Bug-6660), see ``format_token_to_mdx``.
MEASURE_FORMAT_TO_MDX: dict[str, str] = {
    "percent": "0%",
    "percent_2dp": "0.00%",
    "integer": "#,##0",
    "decimal_0": "#,##0",
    "decimal_1": "#,##0.0",
    "decimal_2dp": "#,##0.00",
    "decimal_3": "#,##0.000",
    "decimal_4": "#,##0.0000",
    "decimal_5": "#,##0.00000",
    "decimal_6": "#,##0.000000",
}


def format_token_to_mdx(
    token: str | None, currency: str | None = None,
) -> str | None:
    """Translate a measure format TOKEN to an SSAS/.NET FORMAT_STRING for XMLA.

    ``currency`` is the model's currency (ISO 4217, the ``locale.currency``
    setting); the ``currency`` token uses its symbol and decimals, and the
    built-in default currency when it is not given.

    Returns None for empty/unknown (caller then omits formatting). A value that
    already looks like a literal .NET format string (contains ``# 0 % $``) is
    passed through unchanged, so callers may also store raw format strings.
    """
    if not token:
        return None
    if token == "currency":
        return currency_format_string(currency)
    if token in MEASURE_FORMAT_TO_MDX:
        return MEASURE_FORMAT_TO_MDX[token]
    if any(c in token for c in "#0%$"):
        return token
    return None


HIERARCHY_TIME_UNITS: frozenset[str] = frozenset({
    "year", "half", "quarter", "month", "week", "day", "hour", "none",
})


HIERARCHY_TIME_CALCS: frozenset[str] = frozenset({
    "lag", "parallel_period", "period_to_date", "range", "moving_window",
})


HIERARCHY_DIMENSION_KINDS: frozenset[str] = frozenset({
    "time", "geo", "entity",
})


def is_valid_time_unit(token: str | None) -> bool:
    if token is None or token == "":
        return True
    return token in HIERARCHY_TIME_UNITS


def are_valid_time_calcs(tokens: list[str] | None) -> bool:
    if not tokens:
        return True
    return all(t in HIERARCHY_TIME_CALCS for t in tokens)


def is_valid_dimension_kind(token: str | None) -> bool:
    if token is None or token == "":
        return True
    return token in HIERARCHY_DIMENSION_KINDS


# ---------------------------------------------------------------------------
# Phase 2 — time-intelligence variants
# ---------------------------------------------------------------------------

TIME_VARIANT_NAMES: frozenset[str] = frozenset({
    "lag",
    "prior_year",
    "prior_quarter",
    "prior_month",
    "prior_week",
    "ytd",
    "qtd",
    "mtd",
    "wtd",
    "ytd_prior_year",
    "yoy_growth",
    "yoy_growth_pct",
    "trailing_n",
    "moving_avg_n",
    "last_n_periods",
    "period_to_date",
    "same_period_last_year",
    "lead",
    "cagr",
    "pct_change",
})


# Maps a variant name to the level-capability family that must be present
# on the associated time hierarchy for the variant to be admissible. Used by
# catalog expansion (Phase 2 Step 3) to silently drop variants whose
# family is not supported by the hierarchy the measure binds to.
TIME_VARIANT_FAMILY: dict[str, str] = {
    "lag": "lag",
    "prior_year": "parallel_period",
    "prior_quarter": "parallel_period",
    "prior_month": "parallel_period",
    "prior_week": "parallel_period",
    "ytd": "period_to_date",
    "qtd": "period_to_date",
    "mtd": "period_to_date",
    "wtd": "period_to_date",
    "ytd_prior_year": "period_to_date",
    "yoy_growth": "parallel_period",
    "yoy_growth_pct": "parallel_period",
    "trailing_n": "moving_window",
    "moving_avg_n": "moving_window",
    "last_n_periods": "moving_window",
    "period_to_date": "period_to_date",
    "same_period_last_year": "parallel_period",
    "lead": "lag",
    "cagr": "parallel_period",
    "pct_change": "parallel_period",
}


# Maps a variant name to the time_unit that must be present on at least
# one level of the associated hierarchy. Variants whose unit is not present
# are dropped from the catalog (Phase 2 Q2 decision).
TIME_VARIANT_REQUIRED_UNIT: dict[str, str | None] = {
    "lag": None,                # works against any unit
    "prior_year": "year",
    "prior_quarter": "quarter",
    "prior_month": "month",
    "prior_week": "week",
    "ytd": "year",
    "qtd": "quarter",
    "mtd": "month",
    "wtd": "week",
    "ytd_prior_year": "year",
    "yoy_growth": "year",
    "yoy_growth_pct": "year",
    "trailing_n": None,         # works against any unit; uses measure.trailing_n
    "moving_avg_n": None,       # works against any unit; uses measure.moving_avg_n
    "last_n_periods": None,     # alias for trailing_n
    "period_to_date": "year",   # alias for ytd
    "same_period_last_year": "year",  # alias for prior_year
    "lead": None,               # works against any unit
    "cagr": "year",
    "pct_change": None,         # works against any unit
}


def is_ordinal_counterpart_unit(time_unit: str | None) -> bool:
    """Declared period units whose unique member keys may align by date ordinal.

    Used by same-place comparisons (previous quarter, month or week) only.
    Day and undeclared levels retain their existing repeating-key contract.
    """
    return time_unit is not None and time_unit in TIME_VARIANT_REQUIRED_UNIT.values()


def compares_by_identity(kind: str | None) -> bool:
    """A comparison with the previous year matches every level below the year
    by identity (same period last year); the other parallel periods read the
    member at the same place inside the previous parent.
    """
    return kind is not None and TIME_VARIANT_REQUIRED_UNIT.get(kind) == "year"


def is_valid_time_variant(token: str | None) -> bool:
    if token is None or token == "":
        return True
    return token in TIME_VARIANT_NAMES


# Default values applied when a measure has time_variants_enabled=true but
# trailing_n / moving_avg_n columns are NULL (Phase 2 Q3 decision).
TIME_VARIANT_DEFAULT_TRAILING_N = 12
TIME_VARIANT_DEFAULT_MOVING_AVG_N = 30

# Rolling windows require an authored size. CAGR also accepts N: the distance
# in reference-year members already supported by the period-member runtime.
# Its existing omitted value remains the one-member comparison.
TIME_VARIANTS_REQUIRING_N: frozenset[str] = frozenset({"trailing_n", "moving_avg_n"})
TIME_VARIANTS_ACCEPTING_N: frozenset[str] = TIME_VARIANTS_REQUIRING_N | {"cagr"}


# Bug-6222 (F-015-27): variant families that cumulate or window-aggregate
# the base value.  These are semantically incorrect for semi-additive
# measures (e.g. last_non_empty balances) because they sum per-period
# balances instead of carrying the period-end balance forward.  Shared
# constant so both the catalog gate (admissible_variant_kinds) and the
# execution guard (source_sql.py) use the same set.
SEMI_ADDITIVE_INELIGIBLE_FAMILIES: frozenset[str] = frozenset({
    "period_to_date",   # ytd, qtd, mtd, wtd, ytd_prior_year
    "moving_window",    # trailing_n, moving_avg_n
})


def effective_time_calcs(
    calcs: frozenset[str] | set[str] | list[str] | None,
    *,
    has_calendar_rules: bool,
) -> set[str]:
    """Calculations a date hierarchy actually offers.

    A missing list on a time hierarchy is the unset default, so the period
    families are available. A saved empty list stays empty. An explicit
    list is kept as written.
    """
    if calcs is None:
        if not has_calendar_rules:
            return set()
        return {"lag", "parallel_period", "period_to_date", "moving_window"}
    return {token for token in calcs if token}


def period_to_date_aggregation_reason(kind: str, aggregation: str | None) -> str | None:
    """Native cumulative statistics supported by the existing period emitter."""
    if TIME_VARIANT_FAMILY.get(kind) != "period_to_date":
        return None
    if (aggregation or "sum").lower() in _REBUILT_RUNNING:
        return None
    return (
        f"The {kind!r} period-to-date variant supports sum/count, avg, min/max "
        f"and exact distinct count bases; {aggregation} has no supported cumulative statistic."
    )


def admissible_variant_kinds(
    *,
    level_units: frozenset[str] | set[str],
    semi_additive_behavior: str | None = None,
    base_aggregation: str | None = "sum",
    **_unused,
) -> list[str]:
    """The canonical kinds a base measure may have (Bug-11016, Bug-11019).

    ``level_units`` are the declared time units of the levels of every time
    hierarchy built on the measure's Default date dimension. A kind that
    refers to a unit (year to date refers to the year) needs a level of that
    unit; the neighbour kinds need only the date. The aggregation rule is
    ``variant_aggregation_reason``. Nothing else decides: not a hierarchy's
    calendar type, not a per-level list of calculations.
    """
    units = set(level_units)
    return [
        kind for kind in kinds_allowed_for_aggregation(
            base_aggregation, semi_additive_behavior,
        )
        if TIME_VARIANT_REQUIRED_UNIT[kind] is None
        or TIME_VARIANT_REQUIRED_UNIT[kind] in units
    ]


def missing_unit_reason(kind: str) -> str:
    """Why a kind that refers to a unit is not offered: no level of that unit."""
    unit = TIME_VARIANT_REQUIRED_UNIT[kind]
    return (
        f"'{variant_display_label(kind)}' compares by {unit}. No time hierarchy "
        f"built on this measure's Default date dimension has a level whose "
        f"time unit is '{unit}'. Add a {unit} level to a hierarchy built on "
        f"that date."
    )


# ---------------------------------------------------------------------------
# Which time comparisons a base measure's aggregation allows (one owner)
# ---------------------------------------------------------------------------
#
# A time comparison's value is the base measure, with its own aggregation,
# over a moved or extended set of rows (Bug-11016, Bug-11019):
#
# * the counterpart kinds and the neighbour kinds (previous, next, change)
#   read ONE period's finished value, so every aggregation allows them;
# * a running total reads all rows from the start of the parent period. It is
#   rebuilt from per-period parts for a sum, a count, an average (sum and
#   count), a minimum and a maximum, and counted once per value for a
#   distinct count. No other aggregation can be rebuilt;
# * a trailing sum ADDS the values of several periods. Only for a sum or a
#   count is that the measure's value over those periods;
# * a moving average is the average of the periods' values. It is not offered
#   for a distinct count (the periods share members);
# * a measure with a semi-additive behaviour is a balance: it has one value
#   per period and nothing is added or accumulated across periods.
#
# Read by the model service (save rule, catalogue, model health, import) and
# by the query router. Decided from the declared aggregation only.

_RUNNING_KINDS = frozenset({"ytd", "qtd", "mtd", "wtd", "period_to_date", "ytd_prior_year"})
_SUMMING_WINDOW_KINDS = frozenset({"trailing_n", "last_n_periods"})
_MOVING_KINDS = _SUMMING_WINDOW_KINDS | frozenset({"moving_avg_n"})
_REBUILT_RUNNING = frozenset({"sum", "count", "avg", "min", "max", "count_distinct"})
_AGGREGATION_WORDS = {
    "sum": "a sum", "count": "a count", "avg": "an average", "min": "a minimum",
    "max": "a maximum", "count_distinct": "a distinct count",
}


def variant_aggregation_reason(
    kind: str, aggregation: str | None, semi_additive_behavior: str | None = None,
) -> str | None:
    """Why ``kind`` is not defined for this aggregation; None when it is."""
    agg = (aggregation or "sum").lower()
    label = variant_display_label(kind)
    if semi_additive_behavior:
        if kind in _RUNNING_KINDS or kind in _MOVING_KINDS:
            return (
                f"'{label}' adds up or accumulates the values of several "
                f"periods, and a semi-additive measure (behavior: "
                f"{semi_additive_behavior}) is a balance: it has one value "
                f"per period"
            )
        return None
    word = _AGGREGATION_WORDS.get(agg, f"'{agg}'")
    if kind in _SUMMING_WINDOW_KINDS and agg not in ("sum", "count"):
        return (
            f"'{label}' adds up the values of several periods, and the sum of "
            f"the periods' values is not {word} of the measure over those "
            f"periods"
        )
    if kind == "moving_avg_n" and agg == "count_distinct":
        return (
            f"'{label}' averages the periods' values, and a distinct count "
            f"(count_distinct) of each period counts the same members again"
        )
    if kind in _RUNNING_KINDS and agg not in _REBUILT_RUNNING:
        return (
            f"'{label}' is calculated over all rows since the start of the "
            f"period, and {word} cannot be rebuilt from the values of the "
            f"periods"
        )
    return None


def kinds_allowed_for_aggregation(
    aggregation: str | None, semi_additive_behavior: str | None = None,
) -> list[str]:
    """The canonical kinds a base measure with this aggregation may have."""
    return [
        kind for kind in CANONICAL_TIME_VARIANT_ORDER
        if variant_aggregation_reason(kind, aggregation, semi_additive_behavior) is None
    ]


def variant_aggregation_error(
    measure_name: str, kind: str, aggregation: str | None,
    semi_additive_behavior: str | None = None,
) -> str | None:
    """The refusal shown to a modeller or a report user: names the measure and
    its aggregation, says why, and lists the kinds that are allowed."""
    reason = variant_aggregation_reason(kind, aggregation, semi_additive_behavior)
    if reason is None:
        return None
    allowed = ", ".join(
        variant_display_label(k)
        for k in kinds_allowed_for_aggregation(aggregation, semi_additive_behavior)
    )
    agg = (aggregation or "sum").lower()
    described = (
        f"a semi-additive measure ({semi_additive_behavior})" if semi_additive_behavior
        else f"aggregated as {_AGGREGATION_WORDS.get(agg, repr(agg))} ({agg})"
    )
    return (
        f"Measure '{measure_name}' is {described}. {reason}. "
        f"Time comparisons allowed for this measure: {allowed}."
    )


# Window-family kinds (family ``lag`` or ``moving_window``). These operate
# on the fact's own date column and need NEITHER a hierarchy NOR a calendar.
# Their date anchor is the modeller-selected ``date_dimension_column_id``
# (F-015-01), not the hierarchy-derived ``resolved_date_col_id``. Their
# creation eligibility requires only a validated date column (F-015-02).
WINDOW_VARIANT_FAMILIES: frozenset[str] = frozenset({"lag", "moving_window"})


def is_window_variant(kind: str | None) -> bool:
    """True when ``kind`` is a pure-window variant (lag / trailing_n /
    moving_avg_n and their aliases). Window variants order by the fact's own
    ``date_dimension_column_id`` and require no hierarchy or calendar."""
    if kind is None:
        return False
    return TIME_VARIANT_FAMILY.get(kind) in WINDOW_VARIANT_FAMILIES


# Variants that need a bound calendar table to resolve period boundaries.
# Pure-window variants (lag, trailing_n, moving_avg_n) operate on the
# fact's own date column and do not need a calendar.
TIME_VARIANTS_NEEDING_CALENDAR: frozenset[str] = frozenset({
    "prior_year", "prior_quarter", "prior_month", "prior_week",
    "ytd", "qtd", "mtd", "wtd",
    "ytd_prior_year", "yoy_growth", "yoy_growth_pct",
    "period_to_date", "same_period_last_year",
})

# These figures need rows outside the period the user asked to see, including
# every advertised period-to-date, prior-year comparison and date-anchored
# window. Calendar requirements and history requirements are distinct: lag
# and rolling windows need earlier rows even though they need no calendar.
PERIOD_FIGURE_VARIANT_KINDS: frozenset[str] = TIME_VARIANTS_NEEDING_CALENDAR | frozenset({
    "lag", "trailing_n", "last_n_periods", "moving_avg_n",
    # Retained executable/direct-API variants need complete comparison context
    # too. Lead uses future rows; this inventory describes context, not history.
    "pct_change", "cagr", "lead",
})


# ---------------------------------------------------------------------------
# Canonical variant catalog (F-015-13: single source of truth across layers)
# ---------------------------------------------------------------------------
#
# ``TIME_VARIANT_NAMES`` (above) is the *validation* surface — it stays
# permissive so historical rows and raw-API callers carrying alias kinds
# (last_n_periods / period_to_date / same_period_last_year) or the
# undocumented extras (lead / cagr / pct_change) continue to validate. But
# only these 14 kinds are the documented, catalog-admitted, UI-offered
# canon. Eligibility (``/available-variants`` and the single-measure
# ``eligible_variant_kinds``) and the picker converge on this list, so the
# drawer no longer presents semantic duplicates ("YTD" and "Period to date").
CANONICAL_TIME_VARIANT_ORDER: tuple[str, ...] = (
    "lag",
    "prior_year",
    "prior_quarter",
    "prior_month",
    "prior_week",
    "ytd",
    "qtd",
    "mtd",
    "wtd",
    "ytd_prior_year",
    "yoy_growth",
    "yoy_growth_pct",
    "trailing_n",
    "moving_avg_n",
)
CANONICAL_TIME_VARIANTS: frozenset[str] = frozenset(CANONICAL_TIME_VARIANT_ORDER)

# Alias kinds map onto a canonical kind with identical semantics. Used to
# fold aliases at the API boundary so the catalog presents one entry per
# concept.
TIME_VARIANT_ALIASES: dict[str, str] = {
    "last_n_periods": "trailing_n",
    "period_to_date": "ytd",
    "same_period_last_year": "prior_year",
}


def canonical_variant_kind(kind: str | None) -> str | None:
    """Fold an alias variant kind onto its canonical kind; pass through
    canonical and unknown kinds unchanged."""
    if kind is None:
        return None
    return TIME_VARIANT_ALIASES.get(kind, kind)


# Human-readable display labels for variant kinds. The backend uses these to
# build ``suggested_display_name`` so the BI catalog never shows raw tokens
# like "Revenue (ytd_prior_year)" (F-015-22). Mirrors the frontend i18n
# defaults in ``constants/timeVariants.ts`` (English source values).
TIME_VARIANT_DISPLAY_LABELS: dict[str, str] = {
    "lag": "Lag",
    "prior_year": "Prior Year",
    "prior_quarter": "Prior Quarter",
    "prior_month": "Prior Month",
    "prior_week": "Prior Week",
    "ytd": "Year to Date",
    "qtd": "Quarter to Date",
    "mtd": "Month to Date",
    "wtd": "Week to Date",
    "ytd_prior_year": "YTD Prior Year",
    "yoy_growth": "YoY Growth",
    "yoy_growth_pct": "YoY Growth %",
    "trailing_n": "Trailing N",
    "moving_avg_n": "Moving Average N",
    "last_n_periods": "Last N Periods",
    "period_to_date": "Period to Date",
    "same_period_last_year": "Same Period Last Year",
    "lead": "Next Period",
    "cagr": "Compound Annual Growth",
    "pct_change": "Percent Change",
}


def variant_display_label(kind: str) -> str:
    """Human-readable label for a variant kind, falling back to a
    title-cased token for unknown kinds."""
    return TIME_VARIANT_DISPLAY_LABELS.get(kind, kind.replace("_", " ").title())
