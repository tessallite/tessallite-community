"""Exact numeric member types for governed model measures."""

from shared.aggregate_type_mapping import source_numeric_kind
from typing import Literal
from shared.schemas.measure_kinds import is_derived
from shared.type_family import is_money_type

NumericMemberType = Literal["number", "bigint", "currency"]

_COUNT_AGGS = frozenset({"count", "count_distinct", "distinctcount"})
_PRESERVING_AGGS = frozenset({"sum", "min", "max"})
_PRESERVING_VARIANTS = frozenset({
    "lag", "lead", "prior_year", "prior_quarter", "prior_month", "prior_week",
    "same_period_last_year", "ytd", "qtd", "mtd", "wtd", "ytd_prior_year",
    "period_to_date", "trailing_n", "last_n_periods", "yoy_growth",
})


def numeric_aggregate_type(aggregation: str, operand: NumericMemberType) -> NumericMemberType:
    if aggregation in _COUNT_AGGS:
        return "bigint"
    return operand if aggregation in _PRESERVING_AGGS else "number"


def effective_measure_aggregation(measure: dict, aggregation: str | None) -> str | None:
    variant = measure.get("variant_kind")
    agg = str(aggregation or measure.get("default_agg") or "sum").strip().lower()
    if (balance := measure.get("semi_additive_behavior")) and (variant or aggregation is None):
        agg = "avg" if balance == "avg_of_children" else "sum"
    if variant and variant not in _PRESERVING_VARIANTS:
        return None
    if not variant and is_derived(measure):
        if aggregation is None or agg not in _COUNT_AGGS:
            return None
    return agg


def measure_numeric_type(measure: dict, *, aggregation: str | None = None) -> NumericMemberType:
    agg = effective_measure_aggregation(measure, aggregation)
    if agg in _COUNT_AGGS:
        return "bigint"
    if agg not in _PRESERVING_AGGS:
        return "number"
    input_type = measure.get("source_column_data_type") or measure.get("data_type")
    if is_money_type(input_type):
        return "currency"
    if source_numeric_kind(input_type, None) == ("integer", 0):
        return "bigint"
    return "number"
