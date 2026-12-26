"""The aggregate match of a whole-month date window.

A date window of whole calendar months names the same rows as the year and
month keys of the hierarchy the modeller declared on that date. An aggregate
stored by year and month can therefore answer it, although it holds no date.

The caller's query is always matched first. Only when no aggregate serves it is
the equivalent query, with the declared keys in place of the date filter, given
to the same aggregate matcher. It is used for the aggregate answer alone: the
pocket and source routes, the query history and the cache keep the caller's
query (docs/architecture/architecture_period-windows.md, "Text and packed keys").

The key fields come from the caller's bound model surface. A field the persona
does not have cannot be used, and no filter of the query other than the date
window is changed.
"""
from __future__ import annotations

import dataclasses
from datetime import date, datetime, timedelta
from typing import Any, Awaitable, Callable, NamedTuple

import sqlglot
from sqlglot import exp

from shared.connector_qualify import is_date_anchor_type, is_date_type
from shared.semantic.period_key_encoding import (
    ENCODINGS,
    GREGORIAN_CALENDARS,
    is_known,
    key_type_matches,
    month_value,
    year_value,
)
from shared.semantic.variant_date import dimension_date_reference, hierarchy_built_on
from src.ir.logical_query import BoundQuery, LogicalFilter, raw_query_statement
from src.parsing.sql_parser import (
    RawSQL,
    _conjunct_to_filter,
    _flatten_top_level_and,
    _has_unresolvable_where,
)
from src.rewrite.variant_date import statement_time_comparisons
from src.routing.aggregate_population import AggregatePopulationChecker
from src.routing.safe_grain_predicate import _date_literal
from src.semantic.snapshot_resolver import invalid_user_defined_attributes

_LEVEL_SOURCE = {"physical_column": "column", "user_defined_attribute": "uda"}


class _Key(NamedTuple):
    field: Any
    encoding: str


class _Plan(NamedTuple):
    """The year key is present only for a month key that repeats every year."""

    month: _Key
    year: _Key | None

    @property
    def keys(self) -> list[_Key]:
        return [key for key in (self.year, self.month) if key is not None]


async def match_whole_months(
    bound_query: BoundQuery,
    db: Any,
    match: Callable[..., Awaitable[Any]],
    options: dict[str, Any],
) -> tuple[BoundQuery, Any] | None:
    """The equivalent query and the aggregate match that serves it, or None.

    ``match`` is the ordinary aggregate matcher and ``options`` are those of
    the caller's query, so row security admits the same aggregates.
    """
    for query, plan in whole_month_queries(bound_query):
        if await invalid_user_defined_attributes(
            db,
            {getattr(key.field, "user_defined_attribute_id", None) for key in plan.keys},
            bound_query.deployed_shape,
        ):
            continue
        result = await match(query, db, **options)
        if result.aggregate is None:
            continue
        # The keys can live on another table than the date. The aggregate must hold
        # the rows of the caller's query, not only those of the equivalent one.
        proven, _reason = await AggregatePopulationChecker(bound_query, db).proven(result.aggregate)
        if proven:
            return query, result
    return None


def whole_month_queries(bound_query: BoundQuery) -> list[tuple[BoundQuery, _Plan]]:
    """The bound query with its date window written on declared period keys.

    One query for each way the date's hierarchies name a month. All of them
    select the same rows, so the first one an aggregate serves is used.
    """
    window = _date_window(bound_query)
    if window is None:
        return []
    logical = bound_query.logical_query
    if getattr(logical, "has_complex_sql", False) or statement_time_comparisons(bound_query):
        return []
    plans = _period_plans(bound_query, window[0])
    queries = ((_equivalent_query(bound_query, window, plan), plan) for plan in plans)
    return [(query, plan) for query, plan in queries if query is not None]


def _equivalent_query(
    bound_query: BoundQuery, window: tuple[tuple[str, str], date, date], plan: _Plan,
) -> BoundQuery | None:
    logical = bound_query.logical_query
    date_reference, start, end = window
    key_references = {_reference(key.field) for key in plan.keys}
    kept = [
        item for item in bound_query.resolved_filters
        if _filter_reference(bound_query, item.dimension_name) != date_reference
    ]
    if any(_filter_reference(bound_query, item.dimension_name) in key_references for item in kept):
        return None

    residual = _unrepresented_conditions(
        bound_query, date_reference, key_references,
        window_filters=len(bound_query.resolved_filters) - len(kept),
    )
    if residual is None:
        return None
    arms = _key_filters(plan, start, end)
    added: list[LogicalFilter] = []
    names = set(getattr(bound_query, "where_referenced_dimensions", None) or ())
    if len(arms) == 1:
        added = arms[0]
    else:
        residual = [*residual, _any_arm(arms)]
        names |= {key.field.name for key in plan.keys}
    filters = [*kept, *added]
    changes: dict[str, Any] = {
        "filters": [item for item in filters if not item.mandatory],
        "has_unresolvable_where": bool(residual),
    }
    if residual:
        changes.update(_statement_with_where(logical, residual))
    return dataclasses.replace(
        bound_query,
        logical_query=dataclasses.replace(logical, **changes),
        resolved_filters=filters,
        where_referenced_dimensions=names,
    )


def _reference(dimension: Any) -> tuple[str, str] | None:
    """The column or attribute behind a field: its identity under any name."""
    found = dimension_date_reference(dimension)
    return None if found is None else (found[0], str(found[1]))


def _filter_reference(bound_query: BoundQuery, name: str) -> tuple[str, str] | None:
    for fields in (
        bound_query.resolved_dimensions_by_name, bound_query.resolved_filter_dimensions_by_name,
    ):
        field = (fields or {}).get(name)
        if field is not None:
            return _reference(field)
    return None


def _date_window(bound_query: BoundQuery) -> tuple[tuple[str, str], date, date] | None:
    """The date field and the first and last day of a whole-month window.

    None unless the only date condition is one window on one DATE field, with
    plain calendar dates, written by the caller. A timestamp, a bound with a
    time of day and a condition set by the persona keep the caller's query.
    """
    types = getattr(bound_query, "dim_type_by_name", None) or {}
    items = [
        item for item in bound_query.resolved_filters or []
        if is_date_anchor_type(types.get(item.dimension_name))
    ]
    if not items or any(
        item.mandatory or not is_date_type(types.get(item.dimension_name)) for item in items
    ):
        return None
    references = {_filter_reference(bound_query, item.dimension_name) for item in items}
    if len(references) != 1 or None in references:
        return None
    if len(items) == 1 and items[0].operator == "between":
        value = items[0].value
        if not isinstance(value, (list, tuple)) or len(value) != 2:
            return None
        start, end = (_calendar_date(bound) for bound in value)
    elif len(items) == 2:
        bounds = {item.operator: _calendar_date(item.value) for item in items}
        start = bounds.get("gte")
        end = bounds.get("lte")
        if bounds.get("lt") is not None:
            end = bounds["lt"] - timedelta(days=1)
    else:
        return None
    if start is None or end is None or start > end:
        return None
    if start.day != 1 or (end + timedelta(days=1)).day != 1:
        return None
    return references.pop(), start, end


def _calendar_date(value: Any) -> date | None:
    """A calendar date only. A bound carrying a time of day is not a whole day."""
    if isinstance(value, datetime):
        return None
    if isinstance(value, date):
        return value
    if isinstance(value, RawSQL):
        # ``DATE '2025-01-01'``: the parser keeps a typed literal as SQL text.
        node = sqlglot.parse_one(value, read="postgres")
        literal = node.find(exp.Literal) if _date_literal(node) else None
        value = literal.this if literal is not None else None
    if not isinstance(value, str) or len(value) != 10:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _period_plans(bound_query: BoundQuery, date_reference: tuple[str, str]) -> list[_Plan]:
    """The ways the date's declared hierarchies name whole months.

    The keys the query already shows come first. A field that two hierarchies
    declare in different formats is not used: one declaration must be wrong.
    """
    shape = getattr(bound_query, "deployed_shape", None)
    plans: dict[tuple, _Plan] = {}
    formats: dict[Any, set[str]] = {}
    for hierarchy in getattr(shape, "hierarchy_rows", None) or []:
        if (
            hierarchy.get("dimension_kind") != "time"
            or str(hierarchy.get("calendar_type") or "standard").lower() not in GREGORIAN_CALENDARS
            or not hierarchy_built_on(hierarchy, date_reference)
        ):
            continue
        plan = _hierarchy_plan(bound_query, hierarchy)
        if plan is None:
            continue
        identity = tuple((_reference(key.field), key.encoding) for key in plan.keys)
        for reference, encoding in identity:
            formats.setdefault(reference, set()).add(encoding)
        plans.setdefault(identity, plan)
    shown = {_reference(field) for field in bound_query.resolved_dimensions}
    usable = [
        identity for identity in plans
        if all(len(formats[reference]) == 1 for reference, _encoding in identity)
    ]
    usable.sort(key=lambda identity: not {reference for reference, _encoding in identity} <= shown)
    return [plans[identity] for identity in usable]


def _hierarchy_plan(bound_query: BoundQuery, hierarchy: dict[str, Any]) -> _Plan | None:
    months = _level_keys(bound_query, hierarchy, "month")
    if len(months) != 1:
        return None
    if not ENCODINGS[months[0].encoding].cyclic:
        return _Plan(months[0], None)
    years = _level_keys(bound_query, hierarchy, "year")
    return _Plan(months[0], years[0]) if len(years) == 1 else None


def _level_keys(bound_query: BoundQuery, hierarchy: dict[str, Any], unit: str) -> list[_Key]:
    """The caller's fields for the levels of one unit with a declared key format."""
    types = getattr(bound_query, "dim_type_by_name", None) or {}
    fields = [
        *bound_query.resolved_dimensions,
        *(bound_query.resolved_dimensions_by_name or {}).values(),
    ]
    available = {id(field) for field in (bound_query.resolved_dimensions_by_name or {}).values()}
    found: list[_Key] = []
    for level in hierarchy.get("levels") or []:
        encoding = level.get("key_encoding")
        if level.get("time_unit") != unit or not is_known(encoding) or ENCODINGS[encoding].unit != unit:
            continue
        kind = _LEVEL_SOURCE.get(str(level.get("key_attribute_source") or "physical_column"))
        reference = (kind, str(level.get("key_attribute_id")))
        field = next((
            item for item in fields
            if id(item) in available and _reference(item) == reference
            and not getattr(item, "is_measure_as_dimension", False)
            and not getattr(item, "is_invalid", False)
        ), None)
        if field is not None and key_type_matches(encoding, types.get(field.name)):
            found.append(_Key(field, encoding))
    return found


def _key_filters(plan: _Plan, start: date, end: date) -> list[list[LogicalFilter]]:
    """Exact keys of every month of the window, one list of filters per arm.

    A month key that repeats every year is always paired with its year, one
    arm per year, so no month of another year can match.
    """
    by_year: dict[int, list[int]] = {}
    for index in range(start.year * 12 + start.month - 1, end.year * 12 + end.month):
        by_year.setdefault(index // 12, []).append(index % 12 + 1)
    name, encoding = plan.month.field.name, plan.month.encoding
    if plan.year is None:
        return [[_members(name, [
            month_value(encoding, year, month) for year, months in by_year.items() for month in months
        ])]]
    return [
        [
            _members(plan.year.field.name, [year_value(plan.year.encoding, year)]),
            _members(name, [month_value(encoding, year, month) for month in months]),
        ]
        for year, months in by_year.items()
    ]


def _members(name: str, values: list) -> LogicalFilter:
    if len(values) == 1:
        return LogicalFilter(name, "eq", values[0])
    return LogicalFilter(name, "in", values)


def _any_arm(arms: list[list[LogicalFilter]]) -> exp.Expression:
    def condition(item: LogicalFilter) -> exp.Expression:
        column = exp.column(item.dimension_name, quoted=True)
        if item.operator == "eq":
            return column.eq(exp.convert(item.value))
        return column.isin(*item.value)

    return exp.or_(*(exp.and_(*(condition(item) for item in arm)) for arm in arms))


def _unrepresented_conditions(
    bound_query: BoundQuery,
    date_reference: tuple[str, str],
    key_references: set[tuple[str, str] | None],
    *,
    window_filters: int,
) -> list[exp.Expression] | None:
    """The caller's conditions that only the statement holds, without the window.

    None when the window cannot be taken out of the statement exactly, or when
    such a condition reads the date or a period key itself.
    """
    logical = bound_query.logical_query
    if not getattr(logical, "has_unresolvable_where", False):
        return []
    statement = raw_query_statement(logical)
    if not isinstance(statement, exp.Select) or statement.args.get("where") is None:
        return None
    source = statement.args.get("from_")
    if source is not None and source.find(exp.Subquery) is not None:
        return None
    references = {
        str(name).lower(): _reference(field)
        for fields in (
            bound_query.resolved_filter_dimensions_by_name, bound_query.resolved_dimensions_by_name,
        )
        for name, field in (fields or {}).items()
    }
    residual: list[exp.Expression] = []
    removed = 0
    for conjunct in _flatten_top_level_and(statement.args["where"].this):
        item = _conjunct_to_filter(conjunct)
        if item is not None and references.get(item.dimension_name.lower()) == date_reference:
            removed += 1
            continue
        if not _has_unresolvable_where(exp.select("1").where(conjunct)):
            continue
        read = {references.get(column.name.lower()) for column in conjunct.find_all(exp.Column)}
        if read & {date_reference, *key_references}:
            return None
        residual.append(conjunct)
    return residual if removed == window_filters else None


def _statement_with_where(logical: Any, conditions: list[exp.Expression]) -> dict[str, Any]:
    """The statement whose WHERE holds exactly the conditions no filter holds."""
    is_sql = getattr(logical, "raw_query_is_sql", True)
    statement = raw_query_statement(logical) if is_sql and logical.raw_query else None
    if not isinstance(statement, exp.Select):
        statement = exp.select("*")
    statement = statement.where(exp.and_(*conditions), append=False)
    return {
        "raw_query": statement.sql(dialect=logical.input_dialect or "postgres"),
        "raw_query_is_sql": True,
    }
