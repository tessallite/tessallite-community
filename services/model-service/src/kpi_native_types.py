"""Resolve native property types from the deployed KPI and its measure metadata."""

from collections.abc import Iterable, Mapping
from dataclasses import replace

import sqlglot
from sqlglot import exp

from shared.deploy_resolver_core import index_snapshot_rows
from shared.schemas.measure_kinds import default_aggregation
from shared.semantic.kpi_catalogue import KPINativeMetadata, native_kpi_metadata
from shared.semantic.kpi_dependency import extract_kpi_references
from shared.semantic.kpi_expression import (
    ASTNode, BinaryOp, FunctionCall, FUNCTION_REGISTRY, NumberLiteral, StringLiteral,
    UnaryMinus, parse_kpi_expression,
)
from shared.semantic.measure_numeric_type import NumericMemberType, measure_numeric_type, numeric_aggregate_type
from src.deployed_metadata import DeployedFamily
from src.kpi_compiler import (
    CompilerContext,
    KPIUnsupportedPriorPeriodError,
    compile_expression,
    effective_kpi_formula,
    expression_has_time_intelligence,
    outer_reductions,
    resolve_ti_decomposition,
)


def deployed_measure_metadata(family: DeployedFamily) -> dict[str, dict]:
    columns = index_snapshot_rows(family.snapshot, "columns")
    return {
        row["name"]: {
            **row,
            "source_column_data_type": family.measure_source_type(columns.get(str(row.get("source_column_id")))),
        }
        for row in index_snapshot_rows(family.snapshot, "measures").values()
    }


def _common_numeric_type(types: Iterable[NumericMemberType | None]) -> NumericMemberType | None:
    kinds = {kind for kind in types if kind is not None}
    if not kinds:
        return None
    if "number" in kinds:
        return "number"
    return "currency" if "currency" in kinds else "bigint"


def _common_scalar_type(
    nodes: list[exp.Expression | None], measures: dict[str, dict],
) -> NumericMemberType:
    return _common_numeric_type(
        _scalar_type(node, measures) for node in nodes
        if node is not None and not isinstance(node, exp.Null)
    ) or "number"


def _product_type(left: NumericMemberType, right: NumericMemberType) -> NumericMemberType:
    # Two fixed-scale factors can produce more than four decimal places.
    if "number" in (left, right) or left == right == "currency":
        return "number"
    return "currency" if "currency" in (left, right) else "bigint"


def _scalar_type(node: exp.Expression, measures: dict[str, dict]) -> NumericMemberType:
    if isinstance(node, exp.Column):
        return measure_numeric_type(measures.get(node.name, {}), aggregation="sum")
    if isinstance(node, (exp.Paren, exp.Neg, exp.Abs, exp.Round)):
        return _scalar_type(node.this, measures)
    if isinstance(node, exp.Count):
        return "bigint"
    if isinstance(node, (exp.Sum, exp.Min, exp.Max)):
        if isinstance(node.this, exp.Column):
            return measure_numeric_type(measures.get(node.this.name, {}), aggregation=node.key)
        return _scalar_type(node.this, measures)
    if isinstance(node, exp.Literal) and node.is_number:
        return "bigint" if node.is_int else "number"
    if isinstance(node, (exp.Coalesce, exp.Least, exp.Greatest)):
        return _common_scalar_type([node.this, *node.expressions], measures)
    if isinstance(node, exp.Case):
        results = [branch.args["true"] for branch in node.args["ifs"]]
        return _common_scalar_type([*results, node.args.get("default")], measures)
    if isinstance(node, (exp.Add, exp.Sub)):
        return _common_scalar_type([node.this, node.expression], measures)
    if isinstance(node, exp.Mul):
        return _product_type(_scalar_type(node.this, measures), _scalar_type(node.expression, measures))
    return "number"


def _python_scalar_type(
    node: ASTNode, measures: dict[str, dict], context: CompilerContext,
    kpi_value_types: Mapping[str, NumericMemberType],
) -> NumericMemberType | None:
    """Infer the type of a scalar evaluated by the Python fallback."""
    if isinstance(node, NumberLiteral):
        return "bigint" if node.value == int(node.value) else "number"
    if isinstance(node, UnaryMinus):
        return _python_scalar_type(node.operand, measures, context, kpi_value_types)
    if isinstance(node, BinaryOp):
        left = _python_scalar_type(node.left, measures, context, kpi_value_types)
        right = _python_scalar_type(node.right, measures, context, kpi_value_types)
        if left is None or right is None:
            return None
        if node.op == "*":
            return _product_type(left, right)
        return _common_numeric_type((left, right)) if node.op in ("+", "-") else None
    if not isinstance(node, FunctionCall):
        return None

    name, args = node.name, node.args
    function = FUNCTION_REGISTRY.get(name)
    if function is None or not function.min_args <= len(args) <= function.max_args:
        return None
    if function.is_time_intelligence:
        try:
            period = resolve_ti_decomposition(node)
        except KPIUnsupportedPriorPeriodError:
            return None
        if period is None:
            return None
        if period.prior_grain is not None:
            return _python_scalar_type(args[0], measures, context, kpi_value_types)
        if not function.preserves_numeric_type:
            return "number"
        return _compiled_scalar_type(period.base_expression, measures, context)
    if name == "measure" and isinstance(args[0], StringLiteral):
        return measure_numeric_type(measures.get(args[0].value, {}))
    if name == "kpi" and isinstance(args[0], StringLiteral):
        return kpi_value_types.get(args[0].value, "number")
    if name in ("safe_div", "safe_ratio", "div"):
        return "number"
    if name in ("abs", "literal", "round"):
        return _python_scalar_type(args[0], measures, context, kpi_value_types)
    if name in ("coalesce", "if_then_else", "min_of", "max_of"):
        results = args[1:] if name == "if_then_else" else args
        return _common_numeric_type(_python_scalar_type(arg, measures, context, kpi_value_types) for arg in results)
    return None


def _compiled_scalar_type(
    expression: str, measures: dict[str, dict], context: CompilerContext,
) -> NumericMemberType:
    compiled = compile_expression(expression, context)
    if compiled.kpi_names:
        return "number"
    kind = _scalar_type(sqlglot.parse_one(compiled.select_expr, read="postgres"), measures)
    for reduction in outer_reductions(context):
        kind = numeric_aggregate_type(reduction, kind)
    return kind


def _leg_type(
    expression: str | None,
    measures: dict[str, dict],
    context: CompilerContext,
    kpi_value_types: Mapping[str, NumericMemberType],
    guided: dict | None = None,
) -> tuple[NumericMemberType, bool]:
    if not expression:
        return "number", False
    try:
        formula = effective_kpi_formula(expression, guided or {})
    except KPIUnsupportedPriorPeriodError:
        return "number", True
    operation = formula.get("ti_type")
    if formula.get("share_type"):
        return "number", False
    period = bool(operation) or expression_has_time_intelligence(expression)
    reduced = context.at_grain or context.non_additive_agg or context.carry_forward or (
        context.inner_agg and context.outer_agg
    )
    if operation:
        function = FUNCTION_REGISTRY.get(operation)
        if not function or not function.preserves_numeric_type:
            return "number", True
        expression = formula["base_expression"]
        if not reduced:
            # The ungrouped period query compiles its own scalar with no outer setting.
            context = replace(context, outer_agg=None, use_bound_calendar=False)
    try:
        if not operation and (period or extract_kpi_references(expression)):
            # The fallback refuses outer reductions. Each accepted period subtree
            # compiles its own scalar under the same aggregation mode.
            if reduced:
                return "number", period
            period_context = replace(context, outer_agg=None, use_bound_calendar=False)
            kind = _python_scalar_type(
                parse_kpi_expression(expression), measures, period_context, kpi_value_types,
            )
            return kind or "number", period
        return _compiled_scalar_type(expression, measures, context), period
    except (ValueError, sqlglot.errors.SqlglotError):
        return "number", period


def deployed_kpi_native_metadata(
    definition: dict,
    measures: dict[str, dict],
    *,
    target_expression: str | None,
    use_bound_calendar: bool,
    kpi_value_types: Mapping[str, NumericMemberType],
) -> KPINativeMetadata:
    context = CompilerContext(
        calc_agg_mode=definition.get("calc_agg_mode") or "automatic",
        measure_aggs={name: default_aggregation(measure) for name, measure in measures.items()},
        time_column="kpi_date",
        bind_only=True,
        use_bound_calendar=use_bound_calendar,
        **{key: definition.get(key) for key in (
            "at_grain", "non_additive_agg", "carry_forward", "inner_agg", "inner_grain", "outer_agg",
        )},
    )
    expression = definition.get("expression")
    guided = (definition.get("business_definition") or {}).get("_compiled") or {}
    value_type, period_value = _leg_type(expression, measures, context, kpi_value_types, guided)
    native = native_kpi_metadata(definition, period_value=period_value)
    by_id = {str(m.get("id")): m for m in measures.values()}
    if definition.get("kpi_type") == "composite":
        value_type = "number"
    elif not expression:
        value_type = measure_numeric_type(by_id.get(str(native.value_measure_id), {}))

    if target_expression:
        goal_type, _ = _leg_type(target_expression, measures, context, kpi_value_types)
    else:
        goal = by_id.get(str(native.goal_measure_id)) or measures.get(native.goal_measure_name, {})
        goal_type = measure_numeric_type(goal)

    native.value_data_type = value_type
    native.goal_data_type = goal_type
    return native
