"""Date expressions a KPI filter or time window may use (Bug-11038).

A KPI is evaluated "as of now", so its filter values and time-window bounds
may be worked out from the time of the query: ``CURRENT_DATE``,
``DATE_TRUNC('month', now())``, ``CURRENT_DATE - INTERVAL '30 days'``. This
is the KPI exception to "no calendar arithmetic": measures, time comparisons
and user-defined attributes do not get these functions, because their values
are stored in aggregates and must not depend on when a query runs.

The text is parsed and its functions checked by the mechanism every
modeller-written expression uses (``expression_functions``); the list below is
the KPI list. What is accepted is rendered again from the parsed tree as
PostgreSQL, the form every KPI predicate has; the query router translates it
for the model's source with sqlglot. Nothing here depends on the source.
"""
from __future__ import annotations

from sqlglot import exp
from sqlglot.dialects.postgres import Postgres
from sqlglot.optimizer.annotate_types import TypeAnnotator, annotate_types

from shared.schemas.pydantic_models import UserDefinedAttributeFunctionOption
from shared.semantic.expression_functions import parse_scalar_expression, unsupported_functions

_DATE_END_PREFIX = "CAST("
_DATE_END_SUFFIX = " AS DATE) + INTERVAL '1 day'"
_CAPPED_END_PREFIX = "CASE WHEN CURRENT_DATE > "
_CAPPED_END_SUFFIX = " END"


def exclusive_date_end_sql(date_sql: str) -> str:
    """Include the whole final date in a half-open window."""
    return f"{_DATE_END_PREFIX}{date_sql}{_DATE_END_SUFFIX}"


def _capped_end_sql(period_start: str, day_end: str, empty_end: str) -> str:
    return f"{_CAPPED_END_PREFIX}{period_start} THEN {day_end} ELSE {empty_end}{_CAPPED_END_SUFFIX}"


def completed_calendar_days_end_sql(period_start: str) -> str:
    """End a current calendar period after its last completed day, if any."""
    return _capped_end_sql(period_start, exclusive_date_end_sql("CURRENT_DATE - INTERVAL '1 day'"), period_start)


def shift_window_end_sql(end_sql: str, interval: str, *, forward: bool = False) -> str:
    """Shift a window end, keeping the entire final day for date-only bounds."""
    op = "+" if forward else "-"
    shift = f"{op} INTERVAL '{interval}'"
    # Match the date-only boundary emitted by exclusive_date_end_sql. Keep
    # that form after shifting so an enclosing comparison can shift it again.
    if end_sql.startswith(_DATE_END_PREFIX) and end_sql.endswith(_DATE_END_SUFFIX):
        date_sql = end_sql[len(_DATE_END_PREFIX):-len(_DATE_END_SUFFIX)]
        return exclusive_date_end_sql(f"({date_sql}) {shift}")
    # Keep the original empty-window test when a comparison shifts the end again.
    if end_sql.startswith(_CAPPED_END_PREFIX) and end_sql.endswith(_CAPPED_END_SUFFIX):
        period_start, branches = end_sql[len(_CAPPED_END_PREFIX):-len(_CAPPED_END_SUFFIX)].split(" THEN ", 1)
        day_end, empty_end = branches.split(" ELSE ", 1)
        return _capped_end_sql(
            period_start, shift_window_end_sql(day_end, interval, forward=forward), f"({empty_end}) {shift}",
        )
    return f"({end_sql}) {shift}"


_PG_ONLY = (
    " PostgreSQL has no standard equivalent: on another source the query is "
    "refused by that source."
)

KPI_DATE_FUNCTION_CATALOG: list[UserDefinedAttributeFunctionOption] = [
    UserDefinedAttributeFunctionOption(
        name="CURRENT_DATE", signature="CURRENT_DATE", template="CURRENT_DATE",
        description="Today's date. Also written 'today'; 'tomorrow' and 'yesterday' are the day after and before.",
    ),
    UserDefinedAttributeFunctionOption(
        name="CURRENT_TIMESTAMP", signature="CURRENT_TIMESTAMP", template="CURRENT_TIMESTAMP",
        description="The source date and time captured for the KPI. Also written now(), transaction_timestamp() and 'now'.",
    ),
    UserDefinedAttributeFunctionOption(
        name="LOCALTIMESTAMP", signature="LOCALTIMESTAMP", template="LOCALTIMESTAMP",
        description="The source date and time captured for the KPI, without a time zone.",
    ),
    UserDefinedAttributeFunctionOption(
        name="CURRENT_TIME", signature="CURRENT_TIME", template="CURRENT_TIME",
        description="The time of day the query started, with its time zone.",
    ),
    UserDefinedAttributeFunctionOption(
        name="LOCALTIME", signature="LOCALTIME", template="LOCALTIME",
        description="The time of day the query started, without a time zone.",
    ),
    UserDefinedAttributeFunctionOption(
        name="STATEMENT_TIMESTAMP", signature="statement_timestamp()", template="statement_timestamp()",
        description="The date and time the statement started." + _PG_ONLY,
    ),
    UserDefinedAttributeFunctionOption(
        name="CLOCK_TIMESTAMP", signature="clock_timestamp()", template="clock_timestamp()",
        description="The clock time while the statement runs; it can differ from row to row." + _PG_ONLY,
    ),
    UserDefinedAttributeFunctionOption(
        name="TIMEOFDAY", signature="timeofday()", template="CAST(timeofday() AS TIMESTAMP)",
        description="The clock time as text; cast it to compare it with a date." + _PG_ONLY,
    ),
    UserDefinedAttributeFunctionOption(
        name="DATE_TRUNC", signature="DATE_TRUNC('unit', date)", template="DATE_TRUNC('month', CURRENT_DATE)",
        description="The start of the year, quarter, month, week or day a date falls in.",
    ),
    UserDefinedAttributeFunctionOption(
        name="EXTRACT", signature="EXTRACT(part FROM date)", template="EXTRACT(YEAR FROM CURRENT_DATE)",
        description="One part of a date as a number: YEAR, QUARTER, MONTH, WEEK, DAY. Also written date_part('part', date).",
    ),
    UserDefinedAttributeFunctionOption(
        name="AGE", signature="age(date, date)", template="CURRENT_DATE - age(CURRENT_DATE, DATE '2026-01-01')",
        description="The time between two dates, or between a date and today, as an interval." + _PG_ONLY,
    ),
    UserDefinedAttributeFunctionOption(
        name="CAST", signature="CAST(value AS type)", template="CAST(CURRENT_TIMESTAMP AS DATE)",
        description="Turn a value into a date, a timestamp, a time or a number.",
    ),
]
KPI_DATE_FUNCTIONS = {fn.name for fn in KPI_DATE_FUNCTION_CATALOG}
# Names sqlglot gives a call that the list knows under another name.
_ALIASES = {
    "TIMESTAMP_TRUNC": "DATE_TRUNC",
    "DATE_PART": "EXTRACT",
    "NOW": "CURRENT_TIMESTAMP",
    "TRANSACTION_TIMESTAMP": "CURRENT_TIMESTAMP",
}

# PostgreSQL's date input words, each with the standard expression it stands
# for. They are replaced, because a source other than PostgreSQL does not
# read the words.
_DAY = "INTERVAL '1 day'"
_DATE_WORDS = {
    "today": "CURRENT_DATE",
    "tomorrow": f"CAST(CURRENT_DATE + {_DAY} AS DATE)",
    "yesterday": f"CAST(CURRENT_DATE - {_DAY} AS DATE)",
    "now": "CURRENT_TIMESTAMP",
}

# Everything a date expression may be made of. A node of any other kind (a
# field of the model, a subquery, a comparison, an aggregate) is refused.
_ALLOWED_NODES = (
    exp.Func, exp.Literal, exp.Interval, exp.Var, exp.DataType, exp.DataTypeParam,
    exp.Add, exp.Sub, exp.Mul, exp.Div, exp.Neg, exp.Paren, exp.Identifier, exp.Boolean, exp.Null,
)


def _is_iso_date(text: str) -> bool:
    from datetime import date, datetime

    for parse in (date.fromisoformat, datetime.fromisoformat):
        try:
            parse(text.strip())
            return True
        except ValueError:
            continue
    return False


def _not_allowed(node: exp.Expression) -> str:
    return (
        f"{node.sql(dialect='postgres')!r} is not allowed in a KPI date "
        "expression. Use date functions, dates, numbers, intervals and + - * /."
    )


def compile_kpi_date_expression(expression: object) -> str:
    """The expression as PostgreSQL text ready for a KPI predicate.

    ``ValueError`` says why an expression is refused.
    """
    return _validated_date_expression(expression).sql(dialect="postgres", comments=False)


def _annotate_date_arithmetic(annotator: TypeAnnotator, node: exp.Add | exp.Sub) -> exp.Expression:
    """Preserve PostgreSQL's DATE overloads during expression type inference."""
    left, right = node.left, node.right
    left_date, right_date = left.is_type(exp.DType.DATE), right.is_type(exp.DType.DATE)
    if not (left_date or right_date):
        return Postgres.EXPRESSION_METADATA[type(node)]["annotator"](annotator, node)

    if isinstance(node, exp.Sub) and left_date and right_date:
        node.type = exp.DType.INT
    elif (
        left_date and right.is_type(*exp.DataType.INTEGER_TYPES)
        or isinstance(node, exp.Add) and right_date and left.is_type(*exp.DataType.INTEGER_TYPES)
    ):
        node.type = exp.DType.DATE
    else:
        # In particular, DATE with an interval or a time produces a timestamp.
        # Only DATE results need to be distinguished for the window boundary.
        node.type = exp.DType.UNKNOWN
    return node


_BOUND_EXPRESSION_METADATA = {
    **Postgres.EXPRESSION_METADATA,
    exp.Add: {"annotator": _annotate_date_arithmetic},
    exp.Sub: {"annotator": _annotate_date_arithmetic},
}


def compile_kpi_date_bound(expression: object) -> tuple[str, bool]:
    """Compile a custom window bound and report whether it returns a DATE."""
    tree = _validated_date_expression(expression)
    sql = tree.sql(dialect="postgres", comments=False)
    annotate_types(tree, dialect="postgres", expression_metadata=_BOUND_EXPRESSION_METADATA)
    return sql, tree.is_type(exp.DType.DATE)


def _validated_date_expression(expression: object) -> exp.Paren:
    if not isinstance(expression, str) or not expression.strip():
        raise ValueError("a date expression is required")
    tree = parse_scalar_expression(expression.strip(), nothing_else=True)
    wrapper = exp.Paren(this=tree)  # so the root can be replaced like any node

    for node in wrapper.walk():
        if isinstance(node, (exp.Subquery, exp.Select, exp.Window, exp.AggFunc)):
            raise ValueError(_not_allowed(node))
    for node in wrapper.find_all(exp.Column):
        raise ValueError(
            f"{node.sql(dialect='postgres')} is not a date function. A KPI date "
            "expression cannot refer to a field of the model; choose the field "
            "as the filter's dimension and write only its value here."
        )
    for node in wrapper.walk():
        if not isinstance(node, _ALLOWED_NODES):
            raise ValueError(_not_allowed(node))
    refused = unsupported_functions(wrapper, KPI_DATE_FUNCTIONS, _ALIASES)
    if refused:
        raise ValueError(
            f"Unsupported function(s) in a KPI date expression: {', '.join(refused)}. "
            f"Allowed: {', '.join(sorted(KPI_DATE_FUNCTIONS))}."
        )

    for node in list(wrapper.find_all(exp.Anonymous)):
        if _ALIASES.get((node.name or "").upper()) == "CURRENT_TIMESTAMP":
            if node.expressions:
                raise ValueError(f"{node.name}() takes no argument")
            node.replace(exp.CurrentTimestamp())
    for node in list(wrapper.find_all(exp.Literal)):
        if not node.is_string or isinstance(node.parent, (exp.Interval, exp.TimestampTrunc, exp.DateTrunc, exp.Extract)):
            continue
        word = _DATE_WORDS.get(str(node.this).strip().lower())
        if word is not None:
            node.replace(exp.Paren(this=parse_scalar_expression(word)))
        elif not _is_iso_date(str(node.this)):
            raise ValueError(
                f"{node.sql(dialect='postgres')} is not a date. Write a date as "
                "YYYY-MM-DD, or one of 'today', 'tomorrow', 'yesterday', 'now'."
            )
        elif not isinstance(node.parent, exp.Cast):
            node.replace(exp.Cast(this=node.copy(), to=exp.DataType.build(
                "DATE" if len(str(node.this).strip()) == 10 else "TIMESTAMP"
            )))
    return wrapper
