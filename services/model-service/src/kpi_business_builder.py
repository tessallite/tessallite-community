"""KPI Business Builder — definition validation and scope compilation.

Converts a ``business_definition`` JSON (authored by the guided business
builder UI) into the technical artifacts the KPI evaluation pipeline needs:

- ``expression``: KPI DSL expression string
- ``filter_predicates``: list of SQL WHERE clause fragments (semantic names)
- ``time_window_predicates``: SQL WHERE clause fragments for the time window
- ``summary``: human-readable business sentence

All SQL fragments use PostgreSQL-style double-quoted semantic identifiers.
The query-router handles dialect translation downstream.
"""
from __future__ import annotations

import logging
import math
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlglot import exp, parse_one

from shared.connector_qualify import safe_ident
from shared.semantic.kpi_dependency import kpi_reference_literal
from shared.type_family import is_numeric
from shared.typed_member_ref import decode_member_key_token, serialize_jsonb_value
from src.kpi_compiler import (
    calendar_period_start_sql, derive_ti_decomposition, interval_literal,
)
from src.kpi_date_expression import (
    completed_calendar_days_end_sql,
    compile_kpi_date_bound,
    compile_kpi_date_expression,
    exclusive_date_end_sql,
)

log = logging.getLogger(__name__)


class GuidedDateScopeError(ValueError):
    """An authored date restriction cannot be applied."""


# ---------------------------------------------------------------------------
# Compiled output
# ---------------------------------------------------------------------------

@dataclass
class CompiledBusinessKpi:
    expression: str
    filter_predicates: list[str] = field(default_factory=list)
    time_window_predicates: list[str] = field(default_factory=list)
    summary: str = ""
    summary_tokens: dict = field(default_factory=dict)
    time_dimension_name: str | None = None
    kpi_type: str | None = None
    direction: str = "higher_is_better"
    target_expression: str | None = None
    target_value: Decimal | None = None
    target_type: str | None = None
    target_period: str | None = None
    # Base expression before time-intelligence wrapping (for CTE scalar SQL).
    base_expression: str | None = None
    # Time-intelligence metadata for CTE scalar query generation.
    ti_type: str | None = None
    ti_grain: str | None = None
    ti_n_periods: int | None = None
    # Structured time-window bounds (SQL expressions, not predicates).
    time_window_start_sql: str | None = None
    time_window_end_sql: str | None = None
    time_window_end_inclusive: bool = False
    # Share/rank metadata for grouped scalar queries.
    share_type: str | None = None
    share_dimension: str | None = None
    share_n: int | None = None

    @property
    def where_clause(self) -> str | None:
        all_preds = self.filter_predicates + self.time_window_predicates
        if not all_preds:
            return None
        return " AND ".join(all_preds)


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

FORMULA_TYPES = {
    "single_measure",
    "ratio",
    "count_records",
    "count_distinct",
    "moving_average",
    "compare_periods",
    "compare_measures",
    "target_comparison",
    "exception_sla",
    "share_rank",
    "composite_score",
}

TIME_CALCULATION_TYPES = {
    "current",
    "prior_period",
    "period_to_date",
    "trailing_sum",
    "moving_average",
    "lag",
    "lead",
    "percentage_change",
    "yoy_value",
    "yoy_growth_pct",
    "cagr",
}

_ROLLING_DAYS = {f"last_{days}_days": days for days in (7, 14, 30, 60, 90)}
_CALENDAR_PRESETS = {
    **{
        f"{prefix}_{grain}": (grain, periods)
        for prefix, periods in (("this", 0), ("last", 1), ("last_complete", 1))
        for grain in ("week", "month", "quarter", "year")
    },
    **{f"last_{count}_months": ("month", count) for count in (3, 6, 12)},
}
_LEGACY_TOMORROW_SQL = "CURRENT_DATE + INTERVAL '1 day'"

_RELATIVE_PRESETS = {
    "today",
    *_CALENDAR_PRESETS,
    *_ROLLING_DAYS,
}
TIME_WINDOW_PRESETS = {*_RELATIVE_PRESETS, "custom_range"}
_TIME_WINDOW_DIMENSION_REQUIRED = "Select a date dimension for the KPI time window."

# Bug-5924: top_n/bottom_n were previously listed here and in the frontend
# BusinessFilterOp union, but the compiler always rejected them ("requires
# measure-based ranking" — never implemented end to end) and the UI never
# rendered them as an option. Removed from the public contract rather than
# left half-advertised; see docs/execution/execution_future-features.md if
# ranking filters are approved for a later phase.
FILTER_OPERATORS = {
    "eq", "ne", "gt", "gte", "lt", "lte",
    "in", "not_in",
    "between",
    "like", "not_like",
    "is_null", "is_not_null",
}

# Operators whose value can be a date expression (filter mode "expression").
EXPRESSION_FILTER_OPERATORS = FILTER_OPERATORS - {
    "like", "not_like", "is_null", "is_not_null",
}

PERIOD_GRAINS = {"day", "week", "month", "quarter", "year"}

COMPARISON_TYPES = {
    "prior_period",
    "same_period_last_year",
    "yoy",
    "yoy_growth_pct",
    "mom",
    "qoq",
}

AGGREGATION_TYPES = {"sum", "avg", "min", "max", "count", "count_distinct"}


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

def validate_business_definition(
    defn: dict,
    measure_ids: set[str],
    dimension_ids: set[str],
    time_dimension_ids: set[str],
    parameter_names: set[str] | None = None,
) -> list[str]:
    """Validate a business_definition dict.

    Returns a list of error strings. Empty list means valid.
    """
    errors: list[str] = []

    if not isinstance(defn, dict):
        return ["business_definition must be a JSON object"]

    if defn.get("builder") != "business_kpi":
        errors.append("builder must be 'business_kpi'")

    version = defn.get("version")
    if version != 1:
        errors.append(f"unsupported version: {version}")

    formula = defn.get("formula")
    if not isinstance(formula, dict):
        errors.append("formula is required and must be an object")
        return errors

    formula_type = formula.get("type")
    if formula_type not in FORMULA_TYPES:
        errors.append(f"unknown formula type: {formula_type}")
        return errors

    errors.extend(_validate_formula(formula, formula_type, measure_ids, dimension_ids))

    time_calc = formula.get("time_calculation")
    if time_calc and isinstance(time_calc, dict):
        errors.extend(_validate_time_calculation(time_calc))

    time_window = defn.get("time_window")
    if time_window and isinstance(time_window, dict):
        errors.extend(_validate_time_window(time_window, dimension_ids, time_dimension_ids))

    filters = defn.get("filters")
    if filters:
        if not isinstance(filters, list):
            errors.append("filters must be an array")
        else:
            for i, f in enumerate(filters):
                errors.extend(_validate_filter(f, i, dimension_ids, time_dimension_ids, parameter_names))

    target = defn.get("target")
    if target and isinstance(target, dict):
        errors.extend(_validate_target(target, measure_ids))

    return errors


def _validate_formula(
    formula: dict,
    formula_type: str,
    measure_ids: set[str],
    dimension_ids: set[str],
) -> list[str]:
    errors: list[str] = []

    if formula_type == "single_measure":
        mid = formula.get("measure_id")
        if not mid:
            errors.append("formula.measure_id is required for single_measure")
        elif str(mid) not in measure_ids:
            errors.append(f"formula.measure_id {mid} does not belong to this model")
        agg = formula.get("aggregation")
        if agg and agg not in AGGREGATION_TYPES:
            errors.append(f"unknown aggregation: {agg}")

    elif formula_type == "ratio":
        for role in ("numerator_measure_id", "denominator_measure_id"):
            mid = formula.get(role)
            if not mid:
                errors.append(f"formula.{role} is required for ratio")
            elif str(mid) not in measure_ids:
                errors.append(f"formula.{role} {mid} does not belong to this model")

    elif formula_type == "count_records":
        pass

    elif formula_type == "count_distinct":
        did = formula.get("dimension_id")
        if not did:
            errors.append("formula.dimension_id is required for count_distinct")
        elif str(did) not in dimension_ids:
            errors.append(f"formula.dimension_id {did} does not belong to this model")

    elif formula_type == "moving_average":
        mid = formula.get("measure_id")
        if not mid:
            errors.append("formula.measure_id is required for moving_average")
        elif str(mid) not in measure_ids:
            errors.append(f"formula.measure_id {mid} does not belong to this model")
        window = formula.get("window_size")
        if not window or not isinstance(window, int) or window < 2:
            errors.append("formula.window_size must be an integer >= 2")
        grain = formula.get("grain")
        if grain and grain not in PERIOD_GRAINS:
            errors.append(f"unknown grain: {grain}")

    elif formula_type == "compare_periods":
        mid = formula.get("measure_id")
        if not mid:
            errors.append("formula.measure_id is required for compare_periods")
        elif str(mid) not in measure_ids:
            errors.append(f"formula.measure_id {mid} does not belong to this model")
        comp = formula.get("comparison")
        if comp and comp not in COMPARISON_TYPES:
            errors.append(f"unknown comparison type: {comp}")

    elif formula_type == "compare_measures":
        for role in ("measure_a_id", "measure_b_id"):
            mid = formula.get(role)
            if not mid:
                errors.append(f"formula.{role} is required for compare_measures")
            elif str(mid) not in measure_ids:
                errors.append(f"formula.{role} {mid} does not belong to this model")
        mode = formula.get("mode", "absolute")
        if mode not in ("absolute", "percentage"):
            errors.append(f"unknown compare_measures mode: {mode}")

    elif formula_type == "target_comparison":
        mid = formula.get("measure_id")
        if not mid:
            errors.append("formula.measure_id is required for target_comparison")
        elif str(mid) not in measure_ids:
            errors.append(f"formula.measure_id {mid} does not belong to this model")
        t_mid = formula.get("denominator_measure_id")
        if t_mid and str(t_mid) not in measure_ids:
            errors.append(f"formula.denominator_measure_id {t_mid} does not belong to this model")
        mode = formula.get("mode", "variance_pct")
        if mode not in ("variance_pct", "variance_abs", "attainment_pct"):
            errors.append(f"unknown target_comparison mode: {mode}")

    elif formula_type == "exception_sla":
        mid = formula.get("measure_id")
        did = formula.get("dimension_id")
        if not mid and not did:
            errors.append("formula.measure_id or formula.dimension_id is required for exception_sla")
        if mid and str(mid) not in measure_ids:
            errors.append(f"formula.measure_id {mid} does not belong to this model")
        if did and str(did) not in dimension_ids:
            errors.append(f"formula.dimension_id {did} does not belong to this model")
        sla_type = formula.get("sla_type", "compliance_pct")
        if sla_type not in ("compliance_pct", "exception_count", "backlog", "aging_avg", "aging_max", "aging_count"):
            errors.append(f"unknown sla_type: {sla_type}")
        comparator = formula.get("comparator")
        threshold_value = formula.get("threshold_value")
        if sla_type in ("compliance_pct", "exception_count"):
            if not comparator:
                errors.append(f"formula.comparator is required for sla_type '{sla_type}'")
            if threshold_value is None:
                errors.append(f"formula.threshold_value is required for sla_type '{sla_type}'")
        if comparator and comparator not in (">", ">=", "<", "<=", "=", "!="):
            errors.append(f"formula.comparator '{comparator}' is not valid (must be >, >=, <, <=, =, or !=)")

    elif formula_type == "share_rank":
        mid = formula.get("measure_id")
        if not mid:
            errors.append("formula.measure_id is required for share_rank")
        elif str(mid) not in measure_ids:
            errors.append(f"formula.measure_id {mid} does not belong to this model")
        share_type = formula.get("share_type", "share_of_total")
        if share_type not in ("share_of_total", "top_n_contribution", "rank"):
            errors.append(f"unknown share_type: {share_type}")
        by_dim = formula.get("by_dimension_id")
        if not by_dim:
            errors.append("formula.by_dimension_id is required for share_rank (scalar KPI needs a grouping dimension)")
        elif str(by_dim) not in dimension_ids:
            errors.append(f"formula.by_dimension_id {by_dim} does not belong to this model")
        if share_type == "top_n_contribution":
            n = formula.get("n")
            if not n or not isinstance(n, int) or n < 1:
                errors.append("formula.n must be a positive integer for top_n_contribution")

    elif formula_type == "composite_score":
        components = formula.get("components")
        if not components or not isinstance(components, list):
            errors.append("formula.components is required for composite_score")
        else:
            for i, comp in enumerate(components):
                if not isinstance(comp, dict):
                    errors.append(f"formula.components[{i}] must be an object")
                    continue
                cid = comp.get("measure_id") or comp.get("kpi_name")
                if not cid:
                    errors.append(f"formula.components[{i}] requires measure_id or kpi_name")
                elif not comp.get("measure_id"):
                    try:
                        kpi_reference_literal(str(cid))
                    except ValueError as exc:
                        errors.append(f"formula.components[{i}].kpi_name: {exc}")

    return errors


def _validate_time_calculation(time_calc: dict) -> list[str]:
    errors: list[str] = []
    tc_type = time_calc.get("type")
    if tc_type not in TIME_CALCULATION_TYPES:
        errors.append(f"unknown time_calculation type: {tc_type}")
        return errors

    if tc_type in ("trailing_sum", "moving_average", "lag", "lead", "cagr"):
        n = time_calc.get("periods", 1 if tc_type == "cagr" else None)
        if isinstance(n, bool) or not isinstance(n, int) or n < 1:
            errors.append(f"time_calculation.periods must be a positive integer for {tc_type}")

    if tc_type == "period_to_date":
        ptd = time_calc.get("period")
        if ptd and ptd not in ("mtd", "qtd", "ytd", "wtd", "fiscal_ytd"):
            errors.append(f"unknown period_to_date period: {ptd}")

    grain = time_calc.get("grain")
    if grain and grain not in PERIOD_GRAINS:
        errors.append(f"unknown time_calculation grain: {grain}")

    return errors


def _validate_time_window(
    tw: dict,
    dimension_ids: set[str],
    time_dimension_ids: set[str],
) -> list[str]:
    errors: list[str] = []
    did = tw.get("dimension_id")
    if error := _time_window_dimension_error(tw):
        errors.append(error)
    if did:
        sid = str(did)
        if sid not in dimension_ids:
            errors.append(f"time_window.dimension_id {did} does not belong to this model")
        elif sid not in time_dimension_ids:
            errors.append(f"time_window.dimension_id {did} is not a time/date dimension")

    preset = tw.get("preset")
    if preset and preset not in TIME_WINDOW_PRESETS:
        errors.append(f"unknown time_window preset: {preset}")

    if preset == "custom_range":
        start = tw.get("start")
        end = tw.get("end")
        if not start or not end:
            errors.append("custom_range requires start and end dates")
        else:
            # F-017-19: a bound is an ISO date or a date expression from the
            # KPI list (Bug-11038); nothing else is ever put into the SQL.
            for label, val in (("start", start), ("end", end)):
                try:
                    _time_bound_sql(val)
                except ValueError as exc:
                    errors.append(
                        f"custom_range {label} must be an ISO date (YYYY-MM-DD) "
                        f"or a date expression: {exc}"
                    )

    return errors


def _validate_filter(
    f: dict,
    idx: int,
    dimension_ids: set[str],
    time_dimension_ids: set[str],
    parameter_names: set[str] | None,
) -> list[str]:
    errors: list[str] = []
    prefix = f"filters[{idx}]"

    if not isinstance(f, dict):
        return [f"{prefix} must be an object"]

    did = f.get("dimension_id")
    if not did:
        errors.append(f"{prefix}.dimension_id is required")
    elif str(did) not in dimension_ids:
        errors.append(f"{prefix}.dimension_id {did} does not belong to this model")

    op = f.get("operator")
    if op not in FILTER_OPERATORS:
        errors.append(f"{prefix}.operator '{op}' is not supported")

    mode = f.get("mode", "fixed")
    if mode not in ("fixed", "relative", "parameter", "expression"):
        errors.append(f"{prefix}.mode '{mode}' is not supported")

    if mode == "expression":
        # Bug-11038: each value is a date expression from the KPI list.
        if op not in EXPRESSION_FILTER_OPERATORS:
            errors.append(
                f"{prefix}: a date expression can be used with "
                f"{', '.join(sorted(EXPRESSION_FILTER_OPERATORS))} only"
            )
        raw = f.get("value")
        vals = f.get("values") or ([raw] if raw is not None else [])
        if not isinstance(vals, list) or not vals:
            errors.append(f"{prefix}: expression mode requires a date expression")
        else:
            if op == "between" and len(vals) < 2:
                errors.append(f"{prefix}: operator 'between' requires values with 2 elements")
            for val in vals:
                try:
                    compile_kpi_date_expression(val)
                except ValueError as exc:
                    errors.append(f"{prefix}: {exc}")
        return errors

    if mode == "parameter":
        param = f.get("parameter_name")
        if not param:
            errors.append(f"{prefix}: parameter mode requires parameter_name")
        elif parameter_names is not None and param not in parameter_names:
            errors.append(f"{prefix}: parameter '{param}' does not exist in this model")
        if f.get("default_value") is None:
            errors.append(f"{prefix}: parameter filters must have a default_value for scheduled snapshots")

    if mode == "relative":
        if did and str(did) not in time_dimension_ids:
            errors.append(f"{prefix}: relative mode is only valid for time dimensions")
        preset = _relative_filter_preset(f) if "values" in f else None
        if error := _relative_preset_error(preset):
            errors.append(f"{prefix}: {error}")
    elif op in ("eq", "ne", "gt", "gte", "lt", "lte", "like", "not_like"):
        if mode != "parameter":
            values = f.get("values", [f["value"]] if "value" in f else [])
            if not isinstance(values, list) or not values:
                errors.append(f"{prefix}: operator '{op}' requires a value")
            elif values[0] is None and op not in ("eq", "ne"):
                errors.append(f"{prefix}: operator '{op}' cannot take a NULL member")
    elif op in ("in", "not_in"):
        if mode != "parameter":
            vals = f.get("values")
            if not vals or not isinstance(vals, list):
                errors.append(f"{prefix}: operator '{op}' requires a values array")
    elif op == "between":
        if mode != "parameter":
            vals = f.get("values")
            if not vals or not isinstance(vals, list) or len(vals) < 2:
                errors.append(f"{prefix}: operator 'between' requires values with 2 elements")
            elif any(value is None for value in vals):
                errors.append(f"{prefix}: operator 'between' cannot take a NULL member")

    return errors


def _validate_target(target: dict, measure_ids: set[str]) -> list[str]:
    errors: list[str] = []
    tt = target.get("type")
    if tt not in ("static", "measure", "expression", "prior_period"):
        errors.append(f"target.type '{tt}' is not supported")
    if tt == "static" and target.get("value") is None:
        errors.append("target.value is required for static target")
    if tt == "measure":
        mid = target.get("measure_id")
        if not mid and not target.get("expression"):
            errors.append("target.measure_id or target.expression is required for measure target")
        elif mid and str(mid) not in measure_ids:
            errors.append(f"target.measure_id {mid} does not belong to this model")
    if tt == "expression" and not target.get("expression"):
        errors.append("target.expression is required for expression target")
    if tt in ("measure", "expression", "prior_period"):
        if target.get("expression") is not None and not isinstance(target["expression"], str):
            errors.append("target.expression must be text")
    if tt == "prior_period" and target.get("period") is not None and not isinstance(target["period"], str):
        errors.append("target.period must be text")
    return errors


# ---------------------------------------------------------------------------
# Compilation — formula to expression
# ---------------------------------------------------------------------------

def compile_business_definition(
    defn: dict,
    measure_name_map: dict[str, str],
    dimension_name_map: dict[str, str],
    time_dim_name_map: dict[str, str] | None = None,
    parameter_defaults: dict[str, Any] | None = None,
    dimension_data_types: dict[str, str] | None = None,
    *,
    parameter_placeholders: bool | set[str] = False,
    calendars: dict[str, tuple[str, int | None]] | None = None,
    bind_only: bool = False,
) -> CompiledBusinessKpi:
    """Compile a validated business_definition into evaluation artifacts.

    Parameters
    ----------
    defn : dict
        The validated business_definition JSON.
    measure_name_map : dict
        Map of measure UUID string -> measure name.
    dimension_name_map : dict
        Map of dimension UUID string -> dimension name.
    time_dim_name_map : dict | None
        Map of time dimension UUID string -> column name.
    parameter_defaults : dict | None
        Map of parameter name -> default value.
    dimension_data_types : dict | None
        Map of dimension UUID string -> source column data type. Drives
        column-type-aware literal typing so numeric filters emit bare tokens
        (Bug-6253). When absent, every literal is quoted as a string.
    """
    formula = defn["formula"]
    formula_type = formula["type"]

    result = CompiledBusinessKpi(expression="", kpi_type=formula_type)

    base_expr = _compile_formula_expression(
        formula, formula_type, measure_name_map, dimension_name_map,
    )
    result.base_expression = base_expr
    result.expression = base_expr

    # Populate share/rank metadata — store raw measure as base_expression
    if formula_type == "share_rank":
        result.share_type = formula.get("share_type", "share_of_total")
        by_dim_id = formula.get("by_dimension_id")
        if by_dim_id:
            result.share_dimension = dimension_name_map.get(str(by_dim_id))
        result.share_n = formula.get("n", 10)
        mid = str(formula["measure_id"])
        m_name = measure_name_map.get(mid, mid)
        agg = formula.get("aggregation", "sum").lower()
        if agg not in ("sum", "avg", "min", "max", "count"):
            agg = "sum"
        result.base_expression = f'{agg}(measure("{m_name}"))'

    time_calc = formula.get("time_calculation")
    if isinstance(time_calc, dict) and time_calc.get("type") != "current":
        result.expression = _wrap_time_calc(base_expr, time_calc)

    if decomposition := derive_ti_decomposition(result.expression):
        result.base_expression = decomposition.base_expression
        result.ti_type = decomposition.ti_type
        result.ti_grain = decomposition.ti_grain
        result.ti_n_periods = decomposition.ti_n_periods

    time_window = defn.get("time_window")
    if time_window and isinstance(time_window, dict):
        tw = _compile_time_window(
            time_window, dimension_name_map, time_dim_name_map,
            calendar=(calendars or {}).get(time_window_dimension_id(defn)), bind_only=bind_only,
        )
        result.time_window_predicates = tw.predicates
        result.time_dimension_name = tw.col_name
        result.time_window_start_sql = tw.start_sql
        result.time_window_end_sql = tw.end_sql
        result.time_window_end_inclusive = tw.end_inclusive

    filters = defn.get("filters")
    if filters and isinstance(filters, list):
        result.filter_predicates = _compile_filters(
            filters, dimension_name_map, parameter_defaults,
            dimension_data_types,
            parameter_placeholders=parameter_placeholders,
            calendars=calendars, bind_only=bind_only,
        )

    target = defn.get("target")
    if target and isinstance(target, dict):
        t_type = target.get("type")
        result.target_type = t_type
        if t_type == "static":
            result.target_value = Decimal(str(target["value"]))
        elif t_type == "measure" and not target.get("expression"):
            t_mid = str(target["measure_id"])
            t_name = measure_name_map.get(t_mid, t_mid)
            result.target_expression = f'measure("{t_name}")'
        else:
            result.target_expression = target.get("expression")
            if t_type == "prior_period":
                result.target_period = target.get("period")

    result.direction = business_definition_direction(defn)

    result.summary, result.summary_tokens = _build_summary(defn, measure_name_map, dimension_name_map)

    return result



def business_definition_direction(defn: dict) -> str:
    direction = defn.get("direction")
    if direction in ("higher_is_better", "lower_is_better", "closer_is_better"):
        return direction
    return "higher_is_better"


def _wrap_time_calc(expr: str, tc: dict) -> str:
    """Wrap an expression with a per-component time intelligence function."""
    tc_type = tc.get("type", "current")
    if tc_type == "current":
        return expr
    grain = tc.get("grain", "month")
    periods = tc.get("periods", 1)
    if tc_type == "period_to_date":
        period = tc.get("period", "ytd")
        grain = {"ytd": "year", "qtd": "quarter", "mtd": "month", "wtd": "week"}.get(period, "year")
        function = "fiscal_period_to_date" if period == "fiscal_ytd" else "period_to_date"
        return f'{function}({expr}, "{grain}")'
    if tc_type in ("trailing_sum", "moving_average", "lag", "lead"):
        function = "moving_avg" if tc_type == "moving_average" else tc_type
        return f'{function}({expr}, "{grain}", literal({periods}))'
    if tc_type == "cagr":
        return f'cagr({expr}, literal({periods}))'
    if tc_type in ("yoy_value", "yoy_growth_pct"):
        grain = "year"
    if tc_type in ("percentage_change", "yoy_growth_pct"):
        return f'pct_change({expr}, "{grain}")'
    if tc_type in ("prior_period", "yoy_value"):
        return f'prior_period({expr}, "{grain}")'
    return expr


def _compile_formula_expression(
    formula: dict,
    formula_type: str,
    measure_names: dict[str, str],
    dimension_names: dict[str, str],
) -> str:
    """Build the KPI DSL expression from a formula dict."""

    def _mref(mid_key: str) -> str:
        mid = str(formula[mid_key])
        name = measure_names.get(mid, mid)
        return f'measure("{name}")'

    def _agg_mref(mid_key: str) -> str:
        mid = str(formula[mid_key])
        name = measure_names.get(mid, mid)
        agg = formula.get("aggregation", "sum").lower()
        if agg == "count_distinct":
            return f'count_distinct(measure("{name}"))'
        if agg in ("sum", "avg", "min", "max", "count"):
            return f'{agg}(measure("{name}"))'
        return f'measure("{name}")'

    if formula_type == "single_measure":
        return _agg_mref("measure_id")

    if formula_type == "ratio":
        num = _mref("numerator_measure_id")
        den = _mref("denominator_measure_id")
        num_tc = formula.get("numerator_time_calculation")
        den_tc = formula.get("denominator_time_calculation")
        if num_tc and isinstance(num_tc, dict) and num_tc.get("type") not in (None, "current"):
            num = _wrap_time_calc(num, num_tc)
        if den_tc and isinstance(den_tc, dict) and den_tc.get("type") not in (None, "current"):
            den = _wrap_time_calc(den, den_tc)
        return f"safe_div({num}, {den})"

    if formula_type == "count_records":
        return 'count(literal(1))'

    if formula_type == "count_distinct":
        did = str(formula["dimension_id"])
        name = dimension_names.get(did, did)
        return f'count_distinct(dimension("{name}"))'

    if formula_type == "moving_average":
        mid = str(formula["measure_id"])
        name = measure_names.get(mid, mid)
        grain = formula.get("grain", "month")
        window = formula.get("window_size", 3)
        return f'moving_avg(measure("{name}"), "{grain}", literal({window}))'

    if formula_type == "compare_periods":
        base = _mref("measure_id")
        comparison = formula.get("comparison", "prior_period")
        grain = {"qoq": "quarter", "yoy": "year", "same_period_last_year": "year",
                 "yoy_growth_pct": "year"}.get(comparison, "month")
        function = "pct_change" if comparison in ("mom", "qoq", "yoy_growth_pct") else "prior_period"
        return f'{function}({base}, "{grain}")'

    if formula_type == "compare_measures":
        a = _mref("measure_a_id")
        b = _mref("measure_b_id")
        mode = formula.get("mode", "absolute")
        if mode == "percentage":
            return f"safe_div({a} - {b}, abs({b}))"
        return f"({a} - {b})"

    if formula_type == "target_comparison":
        actual = _mref("measure_id")
        target_mid = formula.get("denominator_measure_id")
        mode = formula.get("mode", "variance_pct")
        if target_mid:
            target = f'measure("{measure_names.get(str(target_mid), str(target_mid))}")'
            if mode == "variance_abs":
                return f"({actual} - {target})"
            if mode == "attainment_pct":
                return f"safe_div({actual}, {target})"
            return f"safe_div({actual} - {target}, abs({target}))"
        return _agg_mref("measure_id")

    if formula_type == "exception_sla":
        sla_type = formula.get("sla_type", "compliance_pct")
        comparator = formula.get("comparator")
        threshold_value = formula.get("threshold_value")
        has_condition = comparator and threshold_value is not None
        if sla_type == "backlog":
            return 'count(literal(1))'
        if sla_type in ("aging_avg", "aging_max", "aging_count"):
            mid = formula.get("measure_id")
            if mid:
                name = measure_names.get(str(mid), str(mid))
                if sla_type == "aging_avg":
                    return f'avg(measure("{name}"))'
                if sla_type == "aging_max":
                    return f'max(measure("{name}"))'
                return f'count(measure("{name}"))'
        if has_condition and formula.get("measure_id"):
            mref = _mref("measure_id")
            case_expr = f'sla_condition({mref}, "{comparator}", literal({threshold_value}), literal(1), literal(0))'
            if sla_type == "exception_count":
                return f'sum({case_expr})'
            return f'safe_div(sum({case_expr}), count(literal(1)))'
        if sla_type == "exception_count":
            return 'count(literal(1))'
        if formula.get("measure_id"):
            total = _mref("measure_id")
            return f"safe_div({total}, count(literal(1)))"
        return 'safe_div(count(literal(1)), count(literal(1)))'

    if formula_type == "share_rank":
        share_type = formula.get("share_type", "share_of_total")
        mid = str(formula["measure_id"])
        name = measure_names.get(mid, mid)
        # Bug-5425 (Option A): emit a registry-valid 1-arg analytics expression.
        # by_dimension and n are NOT encoded in this display/validation string —
        # they flow as structured metadata (share_type / share_dimension /
        # share_n on CompiledBusinessKpi) and are applied at execution by
        # _build_share_sql in kpi_compiler.py, which builds the grouped CTE that
        # partitions by the dimension and limits to N rows. Emitting 2-arg or
        # top_n_contribution forms here would fail FUNCTION_REGISTRY validation
        # on KPI create/update: share_of_total / rank_over are arity 1, and
        # top_n_contribution is not a registered function.
        if share_type == "rank":
            return f'rank_over(measure("{name}"))'
        return f'share_of_total(measure("{name}"))'

    if formula_type == "composite_score":
        components = formula.get("components", [])
        parts = []
        for comp in components:
            w = comp.get("weight", 1.0)
            if comp.get("measure_id"):
                mid = str(comp["measure_id"])
                name = measure_names.get(mid, mid)
                parts.append(f'(literal({w}) * measure("{name}"))')
            elif comp.get("kpi_name"):
                name = kpi_reference_literal(str(comp["kpi_name"]))
                parts.append(f"(literal({w}) * kpi({name}))")
        if not parts:
            return "literal(0)"
        return " + ".join(parts)

    return 'literal(0)'


# ---------------------------------------------------------------------------
# Compilation — time window to WHERE predicates
# ---------------------------------------------------------------------------

@dataclass
class _TimeWindowBounds:
    predicates: list[str]
    col_name: str | None
    start_sql: str | None = None
    end_sql: str | None = None
    end_inclusive: bool = False


def _rolling_start_sql(days_before_today: int) -> str:
    return f"CURRENT_DATE - INTERVAL '{days_before_today} days'"


def _preset_to_bounds(
    preset: str | None, *, include_incomplete_period: bool = True,
    calendar: tuple[str, int | None] | None = None, bind_only: bool = False,
) -> tuple[str | None, str | None]:
    """Return (start_sql, end_sql_exclusive) SQL expressions for a preset.

    end_sql is an EXCLUSIVE upper bound — CTE templates use ``< end_sql``
    so that timestamp columns are not truncated on the last day.
    """
    if preset == "today":
        return "CURRENT_DATE", exclusive_date_end_sql("CURRENT_DATE")
    if preset in _ROLLING_DAYS:
        days = _ROLLING_DAYS[preset]
        if include_incomplete_period:
            return _rolling_start_sql(days - 1), exclusive_date_end_sql("CURRENT_DATE")
        return _rolling_start_sql(days), exclusive_date_end_sql(_rolling_start_sql(1))

    if preset not in _CALENDAR_PRESETS:
        return None, None
    grain, periods = _CALENDAR_PRESETS[preset]
    calendar_type, fiscal_month = calendar or (None, None)
    anchor = calendar_period_start_sql(
        grain, calendar_type=calendar_type, fiscal_year_start_month=fiscal_month,
        bind_only=bind_only,
    )
    if periods:
        offset = interval_literal(periods, grain)
        # Subtract from the period boundary to preserve its first day.
        start, end = f"{anchor} - INTERVAL '{offset}'", anchor
    elif include_incomplete_period:
        return anchor, f"{anchor} + INTERVAL '{interval_literal(1, grain)}'"
    else:
        return anchor, completed_calendar_days_end_sql(anchor)
    return start, end if include_incomplete_period else f"LEAST({end}, CURRENT_DATE)"


def _time_window_predicates(
    col_name: str, start_sql: str | None, end_sql: str | None, *, end_inclusive: bool = False,
) -> list[str]:
    col = safe_ident(col_name)
    predicates = []
    if start_sql:
        predicates.append(f"{col} >= {start_sql}")
    if end_sql:
        predicates.append(f"{col} {'<=' if end_inclusive else '<'} {end_sql}")
    return predicates


def time_window_dimension_id(definition: dict) -> str | None:
    window = definition.get("time_window")
    if isinstance(window, dict) and (dimension_id := window.get("dimension_id")):
        return str(dimension_id)
    return None


def _time_window_dimension_error(window: dict) -> str | None:
    if window.get("preset") and not window.get("dimension_id"):
        return _TIME_WINDOW_DIMENSION_REQUIRED
    return None


def _time_window_preset_bounds(
    window: dict, calendar: tuple[str, int | None] | None, bind_only: bool,
) -> tuple[str | None, str | None]:
    preset = window.get("preset")
    # The guided picker shows the option unchecked until the modeller sets it.
    return _preset_to_bounds(
        preset, include_incomplete_period=window.get("include_incomplete_period", preset not in _ROLLING_DAYS),
        calendar=calendar, bind_only=bind_only,
    )


def _compile_time_window(
    tw: dict,
    dimension_names: dict[str, str],
    time_dim_names: dict[str, str] | None,
    *, calendar: tuple[str, int | None] | None = None, bind_only: bool = False,
) -> _TimeWindowBounds:
    """Return predicates, dimension name, and structured start/end bounds."""
    did = tw.get("dimension_id")
    col_name: str | None = None
    if did:
        sid = str(did)
        col_name = (time_dim_names or {}).get(sid) or dimension_names.get(sid)

    preset = tw.get("preset")
    if not col_name:
        if preset:
            raise GuidedDateScopeError(_TIME_WINDOW_DIMENSION_REQUIRED)
        return _TimeWindowBounds([], None)

    end_inclusive = False
    if preset == "custom_range":
        start, end = tw.get("start"), tw.get("end")
        start_sql, _ = _time_bound_sql(start)
        end_sql, end_is_date = _time_bound_sql(end)
        if end_sql and end_is_date:
            end_sql = exclusive_date_end_sql(end_sql)
        elif end_sql:
            end_inclusive = True
    else:
        start_sql, end_sql = _time_window_preset_bounds(tw, calendar, bind_only)

    predicates = _time_window_predicates(col_name, start_sql, end_sql, end_inclusive=end_inclusive)
    return _TimeWindowBounds(predicates, col_name, start_sql, end_sql, end_inclusive)


def _relative_filter_preset(filter_spec: dict) -> str | None:
    value = filter_spec.get("value")
    values = filter_spec.get("values", [value] if value is not None else [])
    return values[0] if isinstance(values, list) and values and isinstance(values[0], str) else None


def _relative_preset_error(preset: str | None) -> str | None:
    if not preset:
        return "relative mode requires a preset in values[0]"
    if preset == "custom_range":
        return "Use the KPI time window to set a custom date range."
    if preset not in _RELATIVE_PRESETS:
        return f"unknown relative preset '{preset}'"
    return None


def relative_filter_dimension_ids(definition: dict) -> set[str]:
    filters = definition.get("filters")
    if not isinstance(filters, list):
        return set()
    return {
        str(f["dimension_id"]) for f in filters
        if isinstance(f, dict) and f.get("mode") == "relative" and f.get("dimension_id")
    }


def relative_filters_to_recompile(definition: dict) -> list[tuple[str, str]]:
    scope = definition.get("_compiled")
    if not isinstance(scope, dict) or not (predicates := scope.get("filter_predicates")):
        return []
    legacy_today = not scope.get("half_open_time_window") and "time_window_end_inclusive" not in scope
    repair = []
    for f in definition.get("filters") or []:
        if f.get("mode") != "relative" or not f.get("dimension_id"):
            continue
        preset = _relative_filter_preset(f)
        if preset in _CALENDAR_PRESETS or (preset == "today" and legacy_today):
            repair.append((str(f["dimension_id"]), preset))
        elif preset in _ROLLING_DAYS:
            old_start = _rolling_start_sql(_ROLLING_DAYS[preset])
            if any(predicate.endswith(f" >= {old_start}") for predicate in predicates):
                repair.append((str(f["dimension_id"]), preset))
    return repair


def compiled_scope_for_evaluation(
    definition: dict, dimension_names: dict[str, str] | None = None,
    *, calendars: dict[str, tuple[str, int | None]] | None = None, bind_only: bool = False,
) -> dict | None:
    """Correct derived scope in older saved definitions without changing the snapshot."""
    window = definition.get("time_window")
    if isinstance(window, dict) and (error := _time_window_dimension_error(window)):
        raise GuidedDateScopeError(error)
    for f in definition.get("filters") or []:
        if isinstance(f, dict) and f.get("mode") == "relative":
            if error := _relative_preset_error(_relative_filter_preset(f)):
                raise GuidedDateScopeError(error)

    scope = definition.get("_compiled", {})
    if not isinstance(scope, dict):
        return None

    formula = definition.get("formula")
    time_calc = formula.get("time_calculation") if isinstance(formula, dict) else None
    if isinstance(time_calc, dict) and time_calc.get("type") == "lag" and scope.get("ti_type") == "prior_period":
        scope = {**scope, "ti_type": "lag"}

    scope_changed = False
    calendars = calendars or {}
    relative_filters = relative_filters_to_recompile(definition)
    if relative_filters:
        filters = list(scope["filter_predicates"])
        for dimension_id, preset in relative_filters:
            name = (dimension_names or {}).get(dimension_id)
            if name is None:
                continue
            current = _relative_filter_predicates(name, preset, calendars.get(dimension_id), bind_only)
            if preset in _CALENDAR_PRESETS:
                standard = _relative_filter_predicates(name, preset)
                if current == standard:
                    continue
                grain, periods = _CALENDAR_PRESETS[preset]
                # Older definitions truncated the shifted date. Match the
                # entire pair so unrelated predicates keep their saved values.
                old_start = calendar_period_start_sql(
                    grain, f"CURRENT_DATE - INTERVAL '{interval_literal(periods, grain)}'",
                ) if periods else None
                legacy = _time_window_predicates(name, old_start, _preset_to_bounds(preset)[1])
                for at in range(len(filters) - 1):
                    if filters[at:at + 2] == standard or (periods and filters[at:at + 2] == legacy):
                        filters[at:at + 2] = current
                        break
                continue
            col = safe_ident(name)
            if preset == "today":
                old_start = f"{col} = CURRENT_DATE"
            else:
                old_start = f"{col} >= {_rolling_start_sql(_ROLLING_DAYS[preset])}"
            if old_start in filters:
                at = filters.index(old_start)
                # Rolling filters were saved either with the lower bound alone
                # or with tomorrow as the adjacent exclusive upper bound.
                stop = at + 1
                if preset in _ROLLING_DAYS and filters[stop:stop + 1] == [f"{col} < {_LEGACY_TOMORROW_SQL}"]:
                    stop += 1
                filters[at:stop] = current
        if filters != scope["filter_predicates"]:
            scope = {**scope, "filter_predicates": filters}
            scope_changed = True

    predicates = scope.get("time_window_predicates") or []
    preset = window.get("preset") if isinstance(window, dict) else None
    calendar = calendars.get(time_window_dimension_id(definition))
    custom = preset == "custom_range"
    managed_preset = preset == "today" or preset in _ROLLING_DAYS or preset in _CALENDAR_PRESETS
    needs_preset_bounds = bool(predicates) and managed_preset and (
        scope.get("time_window_start_sql"), scope.get("time_window_end_sql"),
    ) != _time_window_preset_bounds(window, calendar, bind_only)
    # Older expression ends could record a day boundary even for timestamps.
    needs_typed_end = (
        custom and window.get("end") and not scope.get("time_window_end_inclusive")
        and _iso_bound(window["end"]) is None
    )
    if (
        isinstance(window, dict) and window.get("dimension_id") and predicates
        and (
            needs_preset_bounds or needs_typed_end or (
                "time_window_end_inclusive" not in scope
                and (not scope.get("half_open_time_window") or custom)
            )
        )
    ):
        # The stored predicate names the dimension as it was compiled for
        # this snapshot, even when the draft has since renamed the dimension.
        col = parse_one(predicates[0], read="postgres").this
        if not isinstance(col, exp.Column):
            raise ValueError("The saved KPI time window has no time column.")
        bounds = _compile_time_window(
            window, {str(window["dimension_id"]): col.name}, None,
            calendar=calendar, bind_only=bind_only,
        )
        scope = {
            **scope,
            "time_window_predicates": bounds.predicates,
            "time_window_start_sql": bounds.start_sql,
            "time_window_end_sql": bounds.end_sql,
            "time_window_end_inclusive": bounds.end_inclusive,
        }
        predicates = bounds.predicates
        scope_changed = True
    if scope_changed:
        scope = {
            **scope,
            "where_clause": " AND ".join((scope.get("filter_predicates") or []) + predicates) or None,
        }
    return scope


# ---------------------------------------------------------------------------
# Compilation — filters to WHERE predicates
# ---------------------------------------------------------------------------

def _time_bound_sql(value: Any) -> tuple[str | None, bool]:
    """Return the SQL for an optional custom bound and whether it is a DATE."""
    if not value:
        return None, False
    bound = _iso_bound(value)
    if isinstance(bound, datetime):
        sql_type = "TIMESTAMP WITH TIME ZONE" if bound.tzinfo is not None else "TIMESTAMP"
        return f"{sql_type} {_quote_val(value.strip())}", False
    if bound is not None:
        return f"DATE {_quote_val(bound.isoformat())}", True
    return compile_kpi_date_bound(value)


def _quote_val(v: Any) -> str:
    s = str(v).replace("'", "''")
    return f"'{s}'"


# Bug-6253: a finite, *safe* integer/decimal literal — optional leading MINUS,
# ASCII digits, optional single ``.`` fraction. Mirrors the query-router
# ``_NUMERIC_LITERAL_RE`` (rewrite/conditions.py): NO exponent, NO leading
# ``+``, NO surrounding whitespace, ``\Z`` end-anchor, ``re.ASCII`` so
# non-ASCII digits fail closed rather than emitting an unparseable bare token.
_NUMERIC_LITERAL_RE = re.compile(r"^-?(\d+(\.\d+)?|\.\d+)\Z", re.ASCII)

# PostgreSQL's largest declared NUMERIC precision. A decoded request key whose
# fixed-point form needs more digits is refused before it is rendered.
_MAX_DECIMAL_KEY_DIGITS = 1000


def _fixed_point_digits(v: Decimal) -> int:
    """Digits ``format(v, "f")`` would emit, computed without formatting."""
    exponent = v.as_tuple().exponent
    if v.is_zero() and exponent >= 0:
        return 1
    return max(v.adjusted() + 1, 1) + max(-exponent, 0)


def _decode_request_key(token: Any) -> Any:
    value = decode_member_key_token(token)
    if isinstance(value, Decimal) and value.is_finite() and (
        _fixed_point_digits(value) > _MAX_DECIMAL_KEY_DIGITS
    ):
        raise ValueError(
            f"decimal member key exceeds {_MAX_DECIMAL_KEY_DIGITS} digits"
        )
    return value


def _numeric_render(v: Any) -> str | None:
    """Render *v* to the bare SQL token it would emit, or ``None`` if unsafe.

    Every candidate — native int/float/Decimal or string — is reduced to a string and
    validated through the SAME strict grammar (``_NUMERIC_LITERAL_RE``) before
    it may be emitted bare. This mirrors the query-router and closes three
    edge cases a bare ``math.isfinite`` check would miss:
      - a very large int (``10**400``) whose ``float()`` conversion would raise
        ``OverflowError`` (a 500) — ``str()`` never overflows and the digit
        string still matches the integer grammar;
      - a float in scientific form (``1e-07`` -> ``'1e-07'``) — rejected by the
        exponent-free grammar, so it falls back to a quoted literal (fail-safe);
      - ``inf`` / ``nan`` floats — rejected.
    Booleans are rejected outright (``True`` must never render as ``1``).
    """
    if isinstance(v, bool):
        return None
    if isinstance(v, float):
        if not math.isfinite(v):
            return None
        rendered = str(v)
    elif isinstance(v, Decimal):
        if not v.is_finite():
            return None
        # Fixed-point form: str(Decimal("1E-7")) is exponent form, which the
        # grammar rejects and would quote a numeric key as text.
        rendered = format(v, "f")
    elif isinstance(v, int):
        rendered = str(v)
    elif isinstance(v, str):
        rendered = v
    else:
        return None
    return rendered if _NUMERIC_LITERAL_RE.match(rendered) else None


def _quote_val_typed(v: Any, col_type: str | None) -> str:
    """Render a filter literal with column-type-aware typing.

    Against a numeric column a strict numeric literal is emitted bare so
    strictly-typed connectors (BigQuery, Snowflake, SQL Server) accept the
    comparison instead of rejecting ``col = '100'``. Every other case — a
    non-numeric column, or a value that is not a strict numeric literal —
    falls back to a quoted string literal (fail-safe: a stray value can
    never break out of the literal).
    """
    if str(col_type or "").strip().casefold() == "jsonb":
        return f"{_quote_val(serialize_jsonb_value(v))}::jsonb"
    if is_numeric(col_type):
        rendered = _numeric_render(v)
        if rendered is not None:
            return rendered
    return _quote_val(v)


def _quote_like_val(v: Any) -> str:
    """Render text as a literal substring pattern with a backslash escape."""
    if isinstance(v, exp.Parameter):
        escaped: exp.Expression = v
        for old, new in (("\\", "\\\\"), ("%", "\\%"), ("_", "\\_")):
            escaped = exp.Replace(
                this=escaped, expression=exp.Literal.string(old),
                replacement=exp.Literal.string(new),
            )
        return exp.Concat(expressions=[
            exp.Literal.string("%"), escaped, exp.Literal.string("%"),
        ]).sql()
    s = str(v).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    s = s.replace("'", "''")
    return f"'%{s}%'"


def _iso_bound(v: Any) -> date | datetime | None:
    """Recognise an ISO date or timestamp before rendering a bound as SQL."""
    if not isinstance(v, str):
        return None

    s = v.strip()
    try:
        return date.fromisoformat(s)
    except ValueError:
        pass
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        return None


def _relative_filter_predicates(
    dimension_name: str, preset: str,
    calendar: tuple[str, int | None] | None = None, bind_only: bool = False,
) -> list[str]:
    return _time_window_predicates(
        dimension_name, *_preset_to_bounds(preset, calendar=calendar, bind_only=bind_only),
    )


def _compile_filters(
    filters: list[dict],
    dimension_names: dict[str, str],
    parameter_defaults: dict[str, Any] | None,
    dimension_data_types: dict[str, str] | None = None,
    *,
    strict: bool = False,
    authored: bool = False,
    parameter_placeholders: bool | set[str] = False,
    calendars: dict[str, tuple[str, int | None]] | None = None,
    bind_only: bool = False,
) -> list[str]:
    """Compile filters to predicates. ``strict`` refuses any filter it cannot
    compile; ``authored`` marks filters of a saved KPI definition, which may
    hold date expressions that a request filter never carries."""
    predicates: list[str] = []

    for f in filters:
        did = f.get("dimension_id")
        if not did:
            if strict:
                raise ValueError("filter is missing dimension_id")
            continue
        dim_name = dimension_names.get(str(did))
        if not dim_name:
            if strict:
                raise ValueError(f"unknown dimension_id {did}")
            continue

        col = safe_ident(dim_name)
        col_type = (dimension_data_types or {}).get(str(did))
        op = f.get("operator", "eq")
        mode = f.get("mode", "fixed")
        # Only batch request filters carry member tokens; authored KPI filters
        # retain their plain JSON values and compile without this decoding.
        if strict and not authored and f.get("member_key_tokens") is True:
            if mode != "fixed":
                raise ValueError("typed member keys require a fixed request filter")
            f = dict(f)
            if "value" in f:
                f["value"] = _decode_request_key(f["value"])
            if "values" in f:
                f["values"] = [_decode_request_key(value) for value in f["values"]]
        if mode == "expression" and (authored or not strict):
            # Bug-11038: a KPI definition's filter value written as a date
            # expression.
            raw_val = f.get("value")
            values = f.get("values") or ([raw_val] if raw_val is not None else [])
            if op not in EXPRESSION_FILTER_OPERATORS:
                raise ValueError(f"operator {op!r} cannot take a date expression")
            pred = _op_to_sql(
                col, op, values, f, col_type, render=compile_kpi_date_expression,
            )
            if not pred:
                raise ValueError(f"a date expression filter on {dim_name!r} has no value")
            predicates.append(pred)
            continue
        if mode not in {"fixed", "parameter", "relative"}:
            if strict:
                raise ValueError(f"unsupported filter mode {mode!r}")
            mode = "fixed"

        if mode == "parameter":
            param_name = f.get("parameter_name", "")
            if parameter_placeholders is True or (
                isinstance(parameter_placeholders, set)
                and param_name.lower() in parameter_placeholders
            ):
                # The parameter CRUD owner validates the declared identity;
                # query-router alone resolves its value, type and precedence.
                from src.parameter_names import validate_parameter_name

                validate_parameter_name(param_name)
                values = [exp.Parameter(this=exp.Var(this=param_name[1:]))]
                pred = _op_to_sql(col, op, values, f, col_type)
                if pred:
                    predicates.append(pred)
                elif strict:
                    raise ValueError(f"operator {op!r} cannot be compiled")
                continue
            default = f.get("default_value")
            val = default
            if parameter_defaults and param_name in parameter_defaults:
                val = parameter_defaults[param_name]
            if val is None:
                if strict:
                    raise ValueError(
                        f"parameter filter {param_name or '<unnamed>'} has no value"
                    )
                continue
            values = [val] if not isinstance(val, list) else val
        elif mode == "relative":
            preset = _relative_filter_preset(f)
            if error := _relative_preset_error(preset):
                raise GuidedDateScopeError(error)
            predicates.extend(
                _relative_filter_predicates(dim_name, preset, (calendars or {}).get(str(did)), bind_only)
            )
            continue
        else:
            raw_val = f.get("value")
            values = f.get("values", [raw_val] if "value" in f else [])

        pred = _op_to_sql(col, op, values, f, col_type)
        if pred:
            predicates.append(pred)
        elif strict:
            raise ValueError(f"operator {op!r} cannot be compiled")

    if strict and filters and not predicates:
        raise ValueError("request filters produced no predicates")
    return predicates


def _op_to_sql(
    col: str, op: str, values: list, f: dict, col_type: str | None = None,
    *, render: Any = None,
) -> str | None:
    """One filter as a predicate. ``render`` turns a value into SQL; without
    it a value is a literal typed after the column."""
    def q(v: Any) -> str:
        if isinstance(v, exp.Parameter):
            return v.sql()
        return render(v) if render is not None else _quote_val_typed(v, col_type)

    if op in ("eq", "ne"):
        if not values:
            return None
        if values[0] is None:
            return f"{col} IS NULL" if op == "eq" else f"{col} IS NOT NULL"
        operator = "=" if op == "eq" else "<>"
        return f"{col} {operator} {q(values[0])}"
    if op not in ("in", "not_in", "is_null", "is_not_null") and any(v is None for v in values):
        raise ValueError(f"operator {op!r} cannot take a NULL member")
    if op == "gt":
        if not values:
            return None
        return f"{col} > {q(values[0])}"
    if op == "gte":
        if not values:
            return None
        return f"{col} >= {q(values[0])}"
    if op == "lt":
        if not values:
            return None
        return f"{col} < {q(values[0])}"
    if op == "lte":
        if not values:
            return None
        return f"{col} <= {q(values[0])}"
    if op in ("in", "not_in"):
        if not values:
            return None
        negate = op == "not_in"
        non_null = [q(v) for v in values if v is not None]
        null_test = f"{col} IS NOT NULL" if negate else f"{col} IS NULL"
        if not non_null:
            return null_test
        operator = "NOT IN" if negate else "IN"
        membership = f"{col} {operator} ({', '.join(non_null)})"
        if len(non_null) == len(values):
            return membership
        conjunction = "AND" if negate else "OR"
        return f"({membership} {conjunction} {null_test})"
    if op == "between":
        if len(values) == 1 and isinstance(values[0], exp.Parameter):
            # The existing parameter owner expands a declared date range.
            return f"{col} BETWEEN {q(values[0])}"
        if len(values) < 2:
            return None
        return f"{col} BETWEEN {q(values[0])} AND {q(values[1])}"
    if op in ("like", "not_like"):
        if not values:
            return None
        operator = "LIKE" if op == "like" else "NOT LIKE"
        escape = exp.Literal.string("\\").sql(dialect="postgres")
        return f"{col} {operator} {_quote_like_val(values[0])} ESCAPE {escape}"
    if op == "is_null":
        return f"{col} IS NULL"
    if op == "is_not_null":
        return f"{col} IS NOT NULL"
    return None


# ---------------------------------------------------------------------------
# Summary builder
# ---------------------------------------------------------------------------

# Every ``summary_tokens`` key whose STRING value is a bare measure NAME.
#
# THE producer/consumer contract for measure renames (Bug-9483). ``measure_rename``
# imports this set to decide which summary strings to rewrite; a private copy
# there drifted the moment ``compare_measures`` was added, leaving a shipped,
# wizard-reachable formula family whose summary still named a measure that no
# longer exists. One owner, exported — the Bug-6574 pattern.
#
# Deliberately EXCLUDED:
#   * ``dimension_name`` — a DIMENSION name; a measure rename must not touch it.
#   * ``filter_dimensions`` — rendered filter LABELS ("region in EMEA, APAC"),
#     not bare names; rewriting inside them would corrupt member values.
# Both exclusions are asserted by the contract test, so widening this set to
# "every *_name key" cannot happen by accident.
MEASURE_NAME_SUMMARY_TOKEN_KEYS = frozenset({
    "measure_name",
    "numerator_name",
    "denominator_name",
    "measure_a_name",
    "measure_b_name",
})


def _build_summary(
    defn: dict,
    measure_names: dict[str, str],
    dimension_names: dict[str, str],
) -> tuple[str, dict]:
    parts: list[str] = []
    formula = defn.get("formula", {})
    formula_type = formula.get("type", "")
    tokens: dict = {"formula_type": formula_type}

    if formula_type == "single_measure":
        mid = str(formula.get("measure_id", ""))
        name = measure_names.get(mid, mid)
        agg = formula.get("aggregation", "sum")
        tokens["aggregation"] = agg
        tokens["measure_name"] = name
        parts.append(f"{agg.title()} of {name}")
    elif formula_type == "ratio":
        n_id = str(formula.get("numerator_measure_id", ""))
        d_id = str(formula.get("denominator_measure_id", ""))
        n_name = measure_names.get(n_id, n_id)
        d_name = measure_names.get(d_id, d_id)
        tokens["numerator_name"] = n_name
        tokens["denominator_name"] = d_name
        parts.append(f"{n_name} / {d_name}")
    elif formula_type == "count_records":
        parts.append("Count of records")
    elif formula_type == "count_distinct":
        did = str(formula.get("dimension_id", ""))
        name = dimension_names.get(did, did)
        tokens["dimension_name"] = name
        parts.append(f"Distinct count of {name}")
    elif formula_type == "moving_average":
        mid = str(formula.get("measure_id", ""))
        name = measure_names.get(mid, mid)
        window = formula.get("window_size", 3)
        grain = formula.get("grain", "month")
        tokens["measure_name"] = name
        tokens["window_size"] = window
        tokens["grain"] = grain
        parts.append(f"{window}-{grain} moving average of {name}")
    elif formula_type == "compare_periods":
        mid = str(formula.get("measure_id", ""))
        name = measure_names.get(mid, mid)
        comp = formula.get("comparison", "prior_period")
        tokens["measure_name"] = name
        tokens["comparison"] = comp
        labels = {
            "prior_period": "vs prior period",
            "same_period_last_year": "vs same period last year",
            "yoy": "year over year",
            "yoy_growth_pct": "YoY growth %",
            "mom": "month over month",
            "qoq": "quarter over quarter",
        }
        parts.append(f"{name} {labels.get(comp, comp)}")
    elif formula_type == "compare_measures":
        a_id = str(formula.get("measure_a_id", ""))
        b_id = str(formula.get("measure_b_id", ""))
        a_name = measure_names.get(a_id, a_id)
        b_name = measure_names.get(b_id, b_id)
        mode = formula.get("mode", "absolute")
        tokens["measure_a_name"] = a_name
        tokens["measure_b_name"] = b_name
        tokens["mode"] = mode
        if mode == "percentage":
            parts.append(f"({a_name} - {b_name}) / {b_name}")
        else:
            parts.append(f"{a_name} - {b_name}")
    elif formula_type == "target_comparison":
        mid = str(formula.get("measure_id", ""))
        name = measure_names.get(mid, mid)
        tokens["measure_name"] = name
        parts.append(f"{name} vs target")
    elif formula_type == "exception_sla":
        sla_type = formula.get("sla_type", "compliance_pct")
        tokens["sla_type"] = sla_type
        parts.append(f"SLA ({sla_type})")
    elif formula_type == "share_rank":
        mid = str(formula.get("measure_id", ""))
        name = measure_names.get(mid, mid)
        share_type = formula.get("share_type", "share_of_total")
        tokens["measure_name"] = name
        tokens["share_type"] = share_type
        parts.append(f"{name} ({share_type})")
    elif formula_type == "composite_score":
        parts.append("Composite score")

    time_calc = formula.get("time_calculation")
    if time_calc and isinstance(time_calc, dict) and time_calc.get("type") != "current":
        tc_type = time_calc["type"]
        tokens["time_calc_type"] = tc_type
        tokens["time_calc_grain"] = time_calc.get("grain", "month")
        tokens["time_calc_periods"] = time_calc.get("periods", 1)
        tc_labels = {
            "prior_period": "prior period",
            "period_to_date": time_calc.get("period", "YTD").upper(),
            "trailing_sum": f"trailing {time_calc.get('periods', '')} {time_calc.get('grain', 'month')}s",
            "moving_average": f"{time_calc.get('periods', '')}-{time_calc.get('grain', 'month')} moving avg",
            "lag": f"lag {time_calc.get('periods', 1)}",
            "lead": f"lead {time_calc.get('periods', 1)}",
            "percentage_change": "% change",
            "yoy_value": "YoY",
            "yoy_growth_pct": "YoY growth %",
        }
        parts.append(tc_labels.get(tc_type, tc_type))

    tw = defn.get("time_window")
    if tw and isinstance(tw, dict):
        preset = tw.get("preset")
        if preset:
            tokens["time_window_preset"] = preset
            label = preset.replace("_", " ")
            parts.append(f"for {label}")

    _OP_DISPLAY = {
        "eq": "=",
        "ne": "!=",
        "gt": ">",
        "gte": ">=",
        "lt": "<",
        "lte": "<=",
        "in": "is one of",
        "not_in": "is not one of",
        "is_null": "is blank",
        "is_not_null": "is not blank",
        "between": "between",
        "like": "contains",
        "not_like": "does not contain",
    }

    filters = defn.get("filters")
    if filters and isinstance(filters, list):
        filter_labels = []
        labels = []
        for f in filters:
            did = str(f.get("dimension_id", ""))
            name = f.get("label") or dimension_names.get(did, did)
            op = f.get("operator", "eq")
            op_display = _OP_DISPLAY.get(op, op)
            vals = f.get("values", [])
            if op in ("is_null", "is_not_null"):
                labels.append(f"{name} {op_display}")
            elif vals:
                labels.append(f"{name} {op_display} {', '.join(str(v) for v in vals[:3])}")
            else:
                labels.append(name)
            filter_labels.append(
                labels[-1] if vals or op in ("is_null", "is_not_null") else name,
            )
        if labels:
            parts.append(f"where {'; '.join(labels)}")
        if filter_labels:
            tokens["filter_dimensions"] = filter_labels

    return " | ".join(parts) if parts else "", tokens
