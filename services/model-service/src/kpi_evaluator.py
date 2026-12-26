"""KPI evaluation pipeline (v2).

Implements the 14-step evaluation pipeline from Section 7.1 of the KPI
requirements specification. Each step is a small function; the pipeline
orchestrator calls them in sequence.

This module evaluates a single KPI. Batch evaluation, ad-hoc evaluation,
and trend-series generation live in the endpoint layer (kpis.py) which
calls this pipeline per-KPI.
"""
from __future__ import annotations

import math
import operator
import time
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal, Optional
from uuid import UUID
from src.kpi_numeric import (
    KpiArithmeticError, arithmetic_budget, calculate, check_expression_budget, kpi_number, round_number,
)

from shared.semantic.kpi_expression import (
    ASTNode,
    BinaryOp,
    FunctionCall,
    StringLiteral,
    UnaryMinus,
    comparison_operand_kind,
    parse_kpi_expression,
    text_operand_value,
)

from shared.semantic.kpi_formatter import (
    KpiPresentation,
    format_variance,
    value_str_if_needed,
)
from src.kpi_threshold import (
    ThresholdResult,
    evaluate_threshold,
    serialize_bands,
)
from src.kpi_trend import (
    TrendResult,
    evaluate_trend,
)


# The Python fallback's reading of the comparison operators the parser admits
# in an if_then_else condition between two numbers
# (shared/semantic/kpi_expression.py).
_COMPARISONS = {
    "=": operator.eq, "<>": operator.ne, "<": operator.lt,
    "<=": operator.le, ">": operator.gt, ">=": operator.ge,
}


class KpiEvaluationError(RuntimeError):
    """A provider failed to compute a value; this is not missing source data."""


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------

_STATUS_COLORS = {
    1: "#388E3C",   # green
    0: "#F57C00",   # amber
    -1: "#D32F2F",  # red
}


@dataclass
class EvaluationContext:
    """Input context for a single KPI evaluation."""
    kpi_id: UUID
    kpi_name: str
    expression: Optional[str] = None
    kpi_type: Optional[str] = None

    # Target configuration
    target_type: Optional[str] = None
    target_value: Optional[Decimal | int | float] = None
    target_measure_id: Optional[UUID] = None
    target_expression: Optional[str] = None

    # Direction and thresholds
    direction: str = "higher_is_better"
    presentation_type: Optional[str] = None
    presentation_meta: Optional[dict] = None

    # Aggregation
    calc_agg_mode: str = "automatic"

    # Trend
    trend_period: str = "month"
    trend_threshold: float = 0.01

    # Formatting
    format_token: Optional[str] = None
    format_custom: Optional[str] = None
    unit_label: Optional[str] = None
    null_display_value: str = "N/A"
    # The model's currency (locale.currency, resolved model -> project ->
    # default) for the money formats; None formats with the default currency.
    currency: Optional[str] = None

    # Distinguish a target query failure from a configured target with no data.
    target_query_failed: bool = False

    @property
    def target_configured(self) -> bool:
        return bool(
            self.target_type not in (None, "none")
            or self.target_expression
            or self.target_query_failed
        )


@dataclass
class MeasureValueProvider:
    """Callback interface for resolving measure values.

    The evaluator does not execute SQL directly. Instead, it calls the
    provider to get measure values. This decouples the evaluator from
    the query-router transport layer.
    """
    get_measure_value: object = None  # async callable: (measure_name: str) -> float | None
    get_kpi_value: object = None      # async callable: (kpi_name: str) -> float | None
    # async callable: (node: FunctionCall) -> float | None — resolves a
    # time-intelligence subtree via decomposed query-router queries. When
    # absent, a TI subtree is an evaluation failure, never a missing value.
    evaluate_time_intelligence: object = None
    # async callable: (left: str, op: str, right: str) -> bool | None —
    # compares two texts through the governed SQL path, so the source
    # database's own text rules decide; None when that query returns no row.
    compare_text: object = None
    # Bug-8682: the KPI's business-definition slice (filters + time window) that
    # an on-miss measure lookup must answer under. LATE-BOUND on purpose: the
    # provider is constructed by the caller, but the slice is per-KPI and is only
    # known inside ``_evaluate_single_kpi``. Without it, a fallback measure
    # lookup issues an UNFILTERED ``SELECT SUM("X") FROM "<model>"`` and answers
    # a different question from the one the KPI asked (the EMEA KPI gets the
    # all-regions number). ``_build_measure_provider``'s closure reads this
    # attribute at CALL time, so setting it after construction takes effect.
    measure_where_clause: str | None = None


@dataclass
class EvaluationResult:
    """Full result of a KPI evaluation."""
    kpi_id: UUID
    value: Optional[Decimal | int | float] = None
    value_str: Optional[str] = None
    target: Optional[Decimal | int | float] = None
    status: Optional[int] = None
    status_label: Optional[str] = None
    status_color: Optional[str] = None
    # Bug-5922: authoritative visual scale fields — must be present on every
    # evaluation path (SQL and Python fallback) so gauge/bullet/RAG visuals
    # render the same scale the backend threshold used for band matching.
    status_position: Optional[Decimal | int | float] = None
    status_score: str | None = None
    status_saturation: Literal["below", "above"] | None = None
    status_bands: Optional[list[dict]] = None
    status_scale_exponent: int | None = None
    trend: Optional[int] = None
    trend_label: Optional[str] = None
    trend_pct: Optional[Decimal | int | float] = None
    # Bug-7238: direction-normalised percentage — positive means improving.
    trend_pct_normalised: Optional[Decimal | int | float] = None
    formatted_value: Optional[str] = None
    formatted_target: Optional[str] = None
    formatted_variance: Optional[str] = None
    formatted_percentage_variance: str | None = None
    evaluation_ms: Optional[int] = None
    error: Optional[str] = None
    # Legacy — retained for API response backward compatibility
    goal: Optional[Decimal | int | float] = None
    formatted_goal: Optional[str] = None


# ---------------------------------------------------------------------------
# Expression value resolution
# ---------------------------------------------------------------------------

async def _resolve_expression_value(
    expression: str,
    provider: MeasureValueProvider,
) -> Optional[Decimal | int | float]:
    """Resolve a KPI expression to a scalar value.

    Walks the AST and evaluates measure() and kpi() references via the
    provider, then computes arithmetic in Python. This is the model-service
    side evaluation for simple cases. Complex expressions with time
    intelligence or aggregation modes are deferred to the query-router
    (Phase 3).
    """
    try:
        ast = parse_kpi_expression(expression)
    except Exception as exc:
        raise KpiEvaluationError(f"The expression cannot be parsed: {exc}") from exc

    pending = [(ast, 1)]
    node_count = 0
    while pending:
        node, depth = pending.pop()
        node_count += 1
        check_expression_budget(node_count, depth)
        children = (node.args if isinstance(node, FunctionCall) else
                    [node.left, node.right] if isinstance(node, BinaryOp) else
                    [node.operand] if isinstance(node, UnaryMinus) else [])
        pending.extend((child, depth + 1) for child in children)
    with arithmetic_budget():
        return await _evaluate_ast(ast, provider)


async def _evaluate_ast(
    node: ASTNode,
    provider: MeasureValueProvider,
) -> Optional[Decimal | int | float]:
    """Recursively evaluate an AST node without narrowing exact operands."""
    from shared.semantic.kpi_expression import (
        BinaryOp,
        NumberLiteral,
        UnaryMinus,
    )

    if isinstance(node, NumberLiteral):
        return kpi_number(node.source_text or node.value)

    if isinstance(node, FunctionCall):
        return await _evaluate_function(node, provider)

    if isinstance(node, BinaryOp):
        left = await _evaluate_ast(node.left, provider)
        right = await _evaluate_ast(node.right, provider)
        if left is None or right is None:
            return None
        if node.op == "+":
            return calculate(operator.add, left, right)
        if node.op == "-":
            return calculate(operator.sub, left, right)
        if node.op == "*":
            return calculate(operator.mul, left, right)
        return None  # division blocked at parse time

    if isinstance(node, UnaryMinus):
        operand = await _evaluate_ast(node.operand, provider)
        return operand.copy_negate() if operand is not None else None

    if isinstance(node, StringLiteral):
        # Text in a numeric position is an error, never a missing value.
        raise KpiEvaluationError(f'The quoted text "{node.value}" is used where a number is needed.')
    raise KpiEvaluationError("The expression contains a part the model service cannot evaluate.")


async def _condition_holds(node: ASTNode, provider: MeasureValueProvider) -> bool | None:
    """Read an if_then_else condition as the compiled SQL CASE does.

    A NULL comparison operand or a NULL numeric condition is unknown, so the
    else value is chosen, as in PostgreSQL. Two numbers compare here. Two
    texts compare under the source database's own rules, through the governed
    SQL path; None means that query returned no row, so there is no value.
    Any other pair is an evaluation error, never an unknown condition.
    """
    if isinstance(node, BinaryOp) and node.op in _COMPARISONS:
        kinds = (comparison_operand_kind(node.left), comparison_operand_kind(node.right))
        if kinds == ("number", "number"):
            left = await _evaluate_ast(node.left, provider)
            right = await _evaluate_ast(node.right, provider)
            return left is not None and right is not None and _COMPARISONS[node.op](left, right)
        if kinds == ("text", "text") and provider.compare_text is not None:
            return await provider.compare_text(
                text_operand_value(node.left), node.op, text_operand_value(node.right),
            )
        if "dimension" in kinds:
            raise KpiEvaluationError(
                "A comparison with dimension() is evaluated row by row, which an "
                "expression that references another KPI cannot do.")
        raise KpiEvaluationError(f"The comparison ({node.op}) of quoted text cannot be evaluated here.")
    condition = await _evaluate_ast(node, provider)
    return condition is not None and condition != 0


async def _evaluate_function(
    node: FunctionCall,
    provider: MeasureValueProvider,
) -> Optional[Decimal | int | float]:
    """Evaluate a function call AST node."""
    fn_name = node.name

    # Reference functions
    if fn_name == "measure":
        if node.args and isinstance(node.args[0], StringLiteral):
            name = node.args[0].value
            if provider.get_measure_value:
                return kpi_number(await provider.get_measure_value(name))
        return None

    if fn_name == "kpi":
        if node.args and isinstance(node.args[0], StringLiteral):
            name = node.args[0].value
            if provider.get_kpi_value:
                return kpi_number(await provider.get_kpi_value(name))
        return None

    if fn_name == "literal":
        if node.args:
            return await _evaluate_ast(node.args[0], provider)
        return None

    # Safe division functions
    if fn_name in ("safe_div", "safe_ratio"):
        if len(node.args) >= 2:
            num = await _evaluate_ast(node.args[0], provider)
            den = await _evaluate_ast(node.args[1], provider)
            if num is None or den is None or den == 0:
                return None
            return calculate(operator.truediv, num, den)
        return None

    if fn_name == "div":
        if len(node.args) >= 3:
            num = await _evaluate_ast(node.args[0], provider)
            den = await _evaluate_ast(node.args[1], provider)
            fallback = await _evaluate_ast(node.args[2], provider)
            if num is None or den is None or den == 0:
                return fallback
            return calculate(operator.truediv, num, den)
        return None

    # Conditional functions
    if fn_name == "coalesce":
        for arg in node.args:
            val = await _evaluate_ast(arg, provider)
            if val is not None:
                return val
        return None

    if fn_name == "if_then_else":
        if len(node.args) >= 3:
            holds = await _condition_holds(node.args[0], provider)
            then_val = await _evaluate_ast(node.args[1], provider)
            else_val = await _evaluate_ast(node.args[2], provider)
            if holds is None:
                return None
            return then_val if holds else else_val
        return None

    # Arithmetic functions
    if fn_name == "abs":
        if node.args:
            val = await _evaluate_ast(node.args[0], provider)
            return val.copy_abs() if val is not None else None
        return None

    if fn_name == "round":
        if len(node.args) >= 2:
            val = await _evaluate_ast(node.args[0], provider)
            decimals = await _evaluate_ast(node.args[1], provider)
            if val is None or decimals is None:
                return None
            return round_number(val, decimals)
        return None

    if fn_name == "min_of":
        if len(node.args) >= 2:
            a = await _evaluate_ast(node.args[0], provider)
            b = await _evaluate_ast(node.args[1], provider)
            if a is None or b is None:
                return None
            return min(a, b)
        return None

    if fn_name == "max_of":
        if len(node.args) >= 2:
            a = await _evaluate_ast(node.args[0], provider)
            b = await _evaluate_ast(node.args[1], provider)
            if a is None or b is None:
                return None
            return max(a, b)
        return None

    # Time intelligence functions — resolved through the provider's TI hook,
    # which decomposes the subtree into simple query-router queries (the
    # same machinery the SQL/business-builder paths use). Without a hook the
    # comparison cannot be computed: the inner expression's current value
    # would be wrong, and a missing value would let coalesce or div replace
    # the failure with a plausible number.
    if fn_name in (
        "prior_period", "period_to_date", "moving_avg", "trailing_sum",
        "lag", "lead", "cagr", "pct_change", "fiscal_period_to_date",
    ):
        if provider.evaluate_time_intelligence:
            return kpi_number(await provider.evaluate_time_intelligence(node))
        raise KpiEvaluationError(f"The time comparison {fn_name}() needs a time dimension")

    # dimension(), sla_condition(), aggregation overrides and windowed
    # analytics exist only in SQL. Their value is unknown here, not NULL.
    raise KpiEvaluationError(f"{fn_name}() cannot be evaluated by the model service here.")


# ---------------------------------------------------------------------------
# Target resolution
# ---------------------------------------------------------------------------

async def _resolve_target(
    ctx: EvaluationContext,
    provider: MeasureValueProvider,
) -> Optional[Decimal | int | float]:
    """Resolve the target value based on target_type."""
    if ctx.target_expression:
        return await _resolve_expression_value(ctx.target_expression, provider)

    if ctx.target_type == "prior_period":
        # A prior-period target requires the derived expression the endpoint
        # supplies, even when the definition has a stored scalar target.
        return None

    # Static values and measure-ID targets are resolved by the endpoint.
    return ctx.target_value


# ---------------------------------------------------------------------------
# Sanitization
# ---------------------------------------------------------------------------

def _sanitize_float(value: Optional[Decimal | int | float]) -> Optional[Decimal | int | float]:
    """Clear non-finite values without narrowing exact finite numbers."""
    if value is None:
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    if isinstance(value, int):
        return value
    return value if math.isfinite(value) else None


# ---------------------------------------------------------------------------
# Main pipeline
# ---------------------------------------------------------------------------

async def evaluate_kpi(
    ctx: EvaluationContext,
    provider: MeasureValueProvider,
    prior_value: Optional[Decimal | int | float] = None,
    *,
    historical_values: list[float] | None = None,
) -> EvaluationResult:
    """Execute the 14-step evaluation pipeline for a single KPI.

    Parameters
    ----------
    ctx : EvaluationContext
        The KPI configuration and metadata.
    provider : MeasureValueProvider
        Callbacks for resolving measure and KPI values.
    prior_value : float | None
        The prior period value for trend evaluation. If None, trend
        will be "Insufficient Data".
    historical_values : list[float] | None
        Governed trailing observations for a saved KPI's z-score. An empty
        list means history is unavailable in this evaluation scope.

    Returns
    -------
    EvaluationResult
    """
    start_ms = time.monotonic_ns()

    # --- Step 1-2: Parse + resolve expression value ---
    value: Optional[Decimal | int | float] = None

    if ctx.expression:
        try:
            value = await _resolve_expression_value(ctx.expression, provider)
        except (KpiArithmeticError, KpiEvaluationError) as exc:
            return EvaluationResult(kpi_id=ctx.kpi_id, error=str(exc), status_label=f"Evaluation failed — {exc}")
    else:
        # No expression configured — cannot evaluate
        return EvaluationResult(
            kpi_id=ctx.kpi_id,
            error="No expression configured for this KPI",
        )

    value_str = value_str_if_needed(kpi_number(value, source=False))
    value = _sanitize_float(value)

    # --- Steps 3-9: Agg mode, time context, semi-additive, RLS,
    # compile, route — handled by the query-router (Phase 3).
    # Value is already resolved and sanitized above.

    # --- Step 11: Evaluate threshold ---
    try:
        target = await _resolve_target(ctx, provider)
    except (KpiArithmeticError, KpiEvaluationError) as exc:
        return EvaluationResult(kpi_id=ctx.kpi_id, error=str(exc), status_label=f"Evaluation failed — {exc}")
    target = _sanitize_float(target)

    threshold_result: Optional[ThresholdResult] = None
    status: Optional[int] = None
    status_label: Optional[str] = None
    status_color: Optional[str] = None
    meta = ctx.presentation_meta or {}
    evaluation_type = meta.get("evaluation_type") or "percentage_of_target"
    bands = meta.get("bands")
    _targetless_types = ("z_score", "percentile_rank", "absolute_value")
    if value is None or bands or ctx.target_configured or target is not None or evaluation_type in _targetless_types:
        threshold_result = evaluate_threshold(
            value=value,
            target=target,
            direction=ctx.direction,
            evaluation_type=evaluation_type,
            bands=bands,
            historical_values=historical_values if historical_values is not None else meta.get("historical_values"),
            peer_values=meta.get("peer_values"),
            colorblind=bool(meta.get("colorblind")),
            target_configured=ctx.target_configured,
        )
        status = threshold_result.status
        status_label = threshold_result.status_label
        status_color = threshold_result.status_color
    band_matched = threshold_result is not None and threshold_result.band_index is not None
    if ctx.target_query_failed and status is None and not band_matched:
        status_label = "Target query failed"

    # --- Step 12: Evaluate trend ---
    trend_result: Optional[TrendResult] = None
    trend_int: Optional[int] = None
    trend_label_str: Optional[str] = None
    trend_pct: Optional[Decimal | int | float] = None

    trend_result = evaluate_trend(
        current_value=value,
        prior_value=prior_value,
        threshold=ctx.trend_threshold,
        direction=ctx.direction,
        target=target,
    )
    trend_int = trend_result.trend
    trend_label_str = trend_result.trend_label
    trend_pct = trend_result.trend_pct
    trend_pct_normalised = trend_result.trend_pct_normalised  # Bug-7238

    # --- Step 13: Format output ---
    presentation = KpiPresentation(ctx.format_token, ctx.format_custom, ctx.unit_label, ctx.currency)
    formatted_value = presentation.render(value, null_display_value=ctx.null_display_value)
    formatted_target = presentation.render(target, null_display_value=ctx.null_display_value)
    abs_variance_str, pct_variance_str = format_variance(
        value, target,
        format_token=ctx.format_token,
        direction=ctx.direction,
        currency=ctx.currency,
    )

    elapsed_ms = int((time.monotonic_ns() - start_ms) / 1_000_000)

    # --- Step 14: Compose response ---
    return EvaluationResult(
        kpi_id=ctx.kpi_id,
        value=value,
        value_str=value_str,
        target=target,
        status=status,
        status_label=status_label,
        status_color=status_color,
        # Bug-5922: include authoritative visual scale fields.
        status_position=threshold_result.ratio if threshold_result else None,
        status_score=threshold_result.score_text if threshold_result else None,
        status_saturation=threshold_result.saturation if threshold_result else None,
        status_bands=serialize_bands(threshold_result.bands_used) if threshold_result else None,
        status_scale_exponent=threshold_result.scale_exponent if threshold_result else None,
        trend=trend_int,
        trend_label=trend_label_str,
        trend_pct=trend_pct,
        trend_pct_normalised=trend_pct_normalised,  # Bug-7238
        formatted_value=formatted_value,
        formatted_target=formatted_target,
        formatted_variance=abs_variance_str,
        formatted_percentage_variance=pct_variance_str,
        evaluation_ms=elapsed_ms,
        # Legacy
        goal=target,
        formatted_goal=formatted_target,
    )
