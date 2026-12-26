"""A time comparison's periods: members of a hierarchy level, from the model's rows.

The rule (owner decision recorded on Bug-11016): a period is a member of a
hierarchy level, as the model's own data defines it. Rolling windows
measure the distance between members on the hierarchy's calendar.

* Membership: a date belongs to a period because the model's rows say so. The
  member list is the persona model query projected to the hierarchy's level
  fields and the date. It carries the persona's default filters and row
  security. An exact-date upper bound can narrow backward-neighbour reads.
* Order: members are ordered by the dates they contain (their first date).
* Lineage: a member is named by its key together with its parents' keys.
* Identity: the value shared by corresponding members under different parents
  (``_identities``): the level's comparison value, the month a declared key
  format names, or the key itself once some key occurs under two parents.
  Identity never comes from order.
* A comparison with the previous year reads the member under the previous
  year whose identity path equals the current member's (``cell_position_sql``).
  A comparison with the previous quarter, month or week reads the member at
  the same place under the previous parent (``positioned_members_sql``). No
  such member: no counterpart. A counterpart that cannot be established, or a
  pair whose identity path two members of one parent share, is undefined.

A level's declared ``time_unit`` chooses which level a kind such as "year to
date" refers to and whether unique period keys may align by date ordinal for
a same-place comparison.
Nothing here reads a name, type name or data value to infer a date or period.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from functools import reduce
from typing import Any, Iterable, Sequence

from sqlglot import exp

from shared.connector_qualify import identifier_node, is_date_type
from shared.schemas.domains.hierarchies import COMPARISON_ROLE
from shared.schemas.measure_formats import (
    TIME_VARIANT_FAMILY,
    TIME_VARIANT_REQUIRED_UNIT,
    is_ordinal_counterpart_unit,
)
from shared.semantic.time_variants_sql import VariantBinding, VariantSqlError, window_period_index_expression
from shared.semantic.calendar_types import CALENDAR_TYPES, normalize_calendar_type
from shared.semantic.period_key_encoding import month_identity_node
from shared.semantic.sql_nodes import call, case_when, case_when_only, fragment, not_equal, number, paren, render
from shared.semantic.variant_date import SETTING_LABEL
from src.ir.logical_query import LogicalFilter, MeasureUndefinedAtGrainError, SemanticBindingError

MAP_SOURCE_ALIAS = "tess_period_rows"


def reads_counterpart(kind: str) -> bool:
    """The kind reads a member under an earlier reference member (prior period,
    growth, prior year to date), not only the order of the members."""
    return TIME_VARIANT_REQUIRED_UNIT.get(kind) is not None and (
        TIME_VARIANT_FAMILY.get(kind) != "period_to_date" or kind == "ytd_prior_year"
    )


@dataclass
class PeriodPlan:
    """How one time comparison reads its periods on one report."""

    token: str
    measure_name: str
    kind: str
    n: int | None
    hierarchy_name: str
    # Dimensions of the member path, top level first. The last one is the
    # level the report shows (the date itself when the report shows the date).
    path: tuple
    date_dimension: Any
    # Index in ``path`` of each period field of the report, by field name.
    report_levels: dict[str, int]
    # Index in ``path`` of the kind's reference level; None for neighbour kinds.
    reference: int | None
    # True when the last member of ``path`` is the date itself, placed below
    # the hierarchy's lowest level (the report shows or filters the date).
    date_below: bool = False
    # Declared year/quarter/month/week levels support relative positions even
    # when their keys do not repeat. Day and undeclared levels keep pooling.
    ordinal_levels: frozenset[int] = frozenset()
    # Declared identities of path levels below the top, by index in ``path``:
    # the comparison value (a dimension bound over the persona surface) or the
    # key format of a month level. Other levels are identified by their key.
    identity_fields: dict[int, Any] = field(default_factory=dict)
    identity_formats: dict[int, str] = field(default_factory=dict)
    # The declaration identifies the map even for operations that do not
    # read it. Only counterpart operations bind/read comparison fields.
    identity_declarations: tuple[tuple[int, str, str], ...] = ()
    calendar: str | None = None
    fiscal_start: int | None = None
    units: tuple[str, ...] = ()

    @property
    def rolling(self) -> bool:
        return TIME_VARIANT_FAMILY.get(self.kind) == "moving_window"

    # Filled by the source rewrite: physical expressions (PostgreSQL form).
    slice_expressions: list[str] = field(default_factory=list)
    report_expressions: dict[str, str] = field(default_factory=dict)

    @property
    def map_key(self) -> tuple:
        return (
            tuple(str(getattr(d, "id", d.name)) for d in self.path),
            self.calendar, self.fiscal_start, self.units,
            tuple(sorted(self.report_levels.items())),
            tuple(sorted(self.ordinal_levels)),
            self.identity_declarations or tuple(sorted(
                (index, str(getattr(d, "id", d.name))) for index, d in self.identity_fields.items()
            )),
            tuple(sorted(self.identity_formats.items())),
        )


def _backing(dimension: Any) -> tuple[str, str] | None:
    uda_id = getattr(dimension, "user_defined_attribute_id", None)
    if uda_id is not None:
        return ("uda", str(uda_id))
    column_id = getattr(dimension, "source_column_id", None)
    if column_id is not None:
        return ("column", str(column_id))
    return None


def _levels(row: dict) -> list[dict]:
    levels = [lvl for lvl in (row.get("levels") or []) if lvl.get("key_attribute_id") is not None]
    return sorted(levels, key=lambda lvl: int(lvl.get("ordinal") or 0))


def _level_key(level: dict) -> tuple[str, str]:
    kind = "uda" if level.get("key_attribute_source") == "user_defined_attribute" else "column"
    return (kind, str(level.get("key_attribute_id")))


def _no_reference_level(measure_name: str, unit: str, hierarchy_name: str) -> MeasureUndefinedAtGrainError:
    where = f"the hierarchy {hierarchy_name!r}" if hierarchy_name else "the report"
    return MeasureUndefinedAtGrainError(
        f"Time-comparison measure {measure_name!r} compares by {unit}, and {where} "
        f"has no {unit} level at or above the level shown, so it has no value at "
        f"this level of detail. Show a {unit} level or a level below it, from "
        f"a hierarchy that has a {unit} level.",
        [measure_name],
        cause=MeasureUndefinedAtGrainError.NO_COMPARISON_LEVEL,
    )


def resolve_period_plan(
    measure: Any,
    kind: str,
    axis: Any,
    *,
    token: str,
    report_dimensions: Sequence[Any],
    model_dimensions: Iterable[Any],
    persona_surface: frozenset[str] | None,
) -> PeriodPlan:
    """Choose the hierarchy and levels a time comparison uses on this report.

    ``report_dimensions`` are the report's grouping fields that are periods of
    the measure's date (``VariantAxis.dimensions``). The comparison follows
    the hierarchy those fields belong to. ``MeasureUndefinedAtGrainError`` is
    raised when the kind has no reference level at the report's level.
    """
    name = getattr(measure, "name", "")
    unit = TIME_VARIANT_REQUIRED_UNIT.get(kind)
    report_keys = {dim.name: _backing(dim) for dim in report_dimensions}
    date_names = {dim.name for dim in report_dimensions if axis.backs(dim)}
    rows = [
        row for row in axis.hierarchy_rows
        if str(row.get("id")) in axis.hierarchy_ids
    ]

    # A candidate hierarchy holds every period field of the report as a level.
    # The date itself may be shown too: it is the finest member, below every
    # level, unless the hierarchy already has it as a level.
    candidates: list[tuple[dict, list[dict], dict[str, int], list[str]]] = []
    for row in rows:
        levels = _levels(row)
        index = {_level_key(level): position for position, level in enumerate(levels)}
        by_level_id = {
            str(level.get("id")): position for position, level in enumerate(levels)
            if level.get("id") is not None
        }
        positions = {}
        named_here = 0
        for dim in report_dimensions:
            # A field addressed as a level of this hierarchy ("Calendar.Month")
            # is that level. Any other field is a level of every hierarchy
            # that keys a level on the same attribute: the same attribute has
            # the same members whichever hierarchy it was picked from.
            if str(getattr(dim, "hierarchy_id", None)) == str(row.get("id")):
                named_here += 1
                level_id = str(getattr(dim, "hierarchy_level_id", None))
                if level_id in by_level_id:
                    positions[dim.name] = by_level_id[level_id]
                    continue
            if report_keys[dim.name] in index:
                positions[dim.name] = index[report_keys[dim.name]]
        row = {**row, "_named_here": named_here}
        below = [n for n in report_keys if n not in positions]
        if any(n not in date_names for n in below):
            continue
        candidates.append((row, levels, positions, below))
    level_names = [n for n in report_keys if n not in date_names]
    if level_names and not candidates:
        raise SemanticBindingError(
            f"Measure {name!r} is a time comparison and follows one hierarchy of "
            f"its date. The period fields on this report "
            f"({', '.join(repr(n) for n in level_names)}) do not all belong to "
            f"one hierarchy built on that date. Use period fields of one hierarchy."
        )

    def _depth(candidate) -> int:
        _row, levels, positions, below = candidate
        return len(levels) if below else max(positions.values())

    def _reference(candidate) -> int | None:
        _row, levels, _positions, _below = candidate
        found = [
            position for position, level in enumerate(levels)
            if level.get("time_unit") == unit and position <= _depth(candidate)
        ]
        return found[0] if found else None

    if unit is not None:
        usable = [c for c in candidates if _reference(c) is not None]
        if not usable:
            shown = candidates[0][0].get("name") if len(candidates) == 1 else ""
            raise _no_reference_level(name, unit, str(shown or ""))
        candidates = usable

    declared = getattr(measure, "hierarchy_id", None)
    candidates.sort(key=lambda c: (
        -c[0].get("_named_here", 0),
        0 if declared is not None and str(c[0].get("id")) == str(declared) else 1,
        0 if c[0].get("is_default_time") else 1,
        str(c[0].get("name") or ""), str(c[0].get("id")),
    ))

    pool = list(report_dimensions) + list(model_dimensions)

    def _dimension_for(key: tuple[str, str], *, the_date: bool = False) -> Any:
        for dim in pool:
            if the_date and not axis.backs(dim):
                continue
            if not the_date and _backing(dim) != key:
                continue
            backing = _backing(dim)
            if persona_surface is not None and (backing is None or backing[1] not in persona_surface):
                continue
            return dim
        raise SemanticBindingError(
            f"Measure {name!r} is a time comparison. A level of the hierarchy "
            f"it follows on this report, a level's comparison value, or its "
            f"{SETTING_LABEL}, is not a field of the model available with your "
            f"current access, so the measure cannot be calculated. Ask the model "
            f"owner to publish the hierarchy's levels, their comparison values "
            f"and the date as fields you can use."
        )

    date_dimension = next((d for d in report_dimensions if d.name in date_names), None)
    if date_dimension is None:
        date_dimension = _dimension_for(("", ""), the_date=True)

    if not candidates:
        # Only the date itself is on the report and no hierarchy is needed.
        return PeriodPlan(
            token=token, measure_name=name, kind=kind, n=getattr(measure, "variant_n", None),
            hierarchy_name="", path=(date_dimension,), date_dimension=date_dimension,
            report_levels={n: 0 for n in date_names}, reference=None, units=("day",),
        )

    row, levels, positions, below = candidates[0]
    depth = _depth(candidates[0])
    in_path = levels[: depth + (0 if below else 1)]
    path = []
    for position, level in enumerate(in_path):
        own = next((d for d in report_dimensions if positions.get(d.name) == position), None)
        path.append(own if own is not None else _dimension_for(_level_key(level)))
    report_levels = dict(positions)
    if below:
        path.append(date_dimension)
        report_levels.update({n: len(path) - 1 for n in below})
    reference = _reference(candidates[0]) if unit is not None else None
    needs_comparison_fields = (
        reads_counterpart(kind) and reference is not None and reference < len(path) - 1
    )
    # Declared identities of the levels below the top. A key format needs no
    # field. A comparison value is a field read through the persona model query,
    # so it binds over the persona surface only for a counterpart with levels
    # below its reference. An own-level counterpart uses position 1, and a
    # running total or neighbour never needs a comparison field (Bug-11904).
    identity_fields: dict[int, Any] = {}
    identity_formats: dict[int, str] = {}
    identity_declarations = []
    for position, level in enumerate(in_path):
        if position == 0:
            continue
        attribute = next((
            item for item in level.get("attributes") or []
            if item.get("role") == COMPARISON_ROLE and item.get("attribute_id") is not None
        ), None)
        if attribute is not None:
            identity_declarations.append((position, attribute.get("attribute_source"), str(attribute["attribute_id"])))
            if needs_comparison_fields:
                identity_fields[position] = _dimension_for((
                    "uda" if attribute.get("attribute_source") == "user_defined_attribute" else "column",
                    str(attribute.get("attribute_id")),
                ))
            continue
        encoding = level.get("key_encoding")
        if month_identity_node(encoding, _col("k")) is not None:
            identity_formats[position] = encoding
    return PeriodPlan(
        token=token, measure_name=name, kind=kind, n=getattr(measure, "variant_n", None),
        hierarchy_name=str(row.get("name") or ""), path=tuple(path),
        date_dimension=date_dimension, report_levels=report_levels,
        reference=reference,
        date_below=bool(below),
        calendar=normalize_calendar_type(row.get("calendar_type")),
        fiscal_start=row.get("fiscal_year_start_month"),
        units=tuple(level.get("time_unit") for level in in_path) + (("day",) if below else ()),
        ordinal_levels=frozenset(
            position for position, level in enumerate(levels[:len(path)])
            if is_ordinal_counterpart_unit(level.get("time_unit"))
        ),
        identity_fields=identity_fields,
        identity_formats=identity_formats,
        identity_declarations=tuple(identity_declarations),
    )


def member_row_fields(plan: PeriodPlan) -> list[str]:
    """The fields of the member list, in the order the member query reads them."""
    names = [dim.name for dim in plan.path]
    for dim in [plan.date_dimension, *plan.identity_fields.values()]:
        if dim.name not in names:
            names.append(dim.name)
    return names


def member_date_bounds(
    plans: Sequence[PeriodPlan], lifted_filters: Sequence[LogicalFilter],
    shown: Sequence[str], date_type: str | None,
) -> list[LogicalFilter]:
    """Future dates cannot affect backward neighbours on an exact-date report."""
    plan = plans[0]
    date = plan.date_dimension
    if (
        not is_date_type(date_type)
        or date.name not in shown
        or plan.report_levels.get(date.name) != len(plan.path) - 1
        or getattr(date, "source_column_id", None) is None
        or getattr(date, "user_defined_attribute_id", None) is not None
        or any(not other.rolling and other.kind not in {"lag", "pct_change"} for other in plans)
    ):
        return []
    return [
        condition for condition in lifted_filters
        if condition.dimension_name == date.name and condition.operator in {"lt", "lte"}
    ]


def member_rows_statement(plan: PeriodPlan, model_reference: str, where: str = "") -> str:
    """The model query that lists each member path with the dates it holds
    and the comparison values of its levels."""
    names = member_row_fields(plan)
    statement = exp.Select(expressions=[_field(n) for n in names]).from_(
        exp.Table(this=identifier_node(model_reference, strip_existing=False)), copy=False,
    ).group_by(*[_field(n) for n in names], copy=False)
    if where:
        statement.set("where", exp.Where(this=fragment(where)))
    return render(statement)


# Node builders of the map statements. The map's own columns (``k0``, ``f1``,
# ``first_date``) are bare names; model fields are quoted like ``safe_ident``.

def _col(name: str, table: str | exp.Identifier | None = None) -> exp.Column:
    return exp.Column(this=exp.to_identifier(name), table=exp.to_identifier(table) if table else None)


def _field(name: str, table: exp.Identifier | None = None) -> exp.Column:
    return exp.Column(this=identifier_node(name, strip_existing=False), table=table)


def _cols(names: Iterable[str]) -> list[exp.Column]:
    return [_col(n) for n in names]


def _over(
    function: exp.Expression, partition: Sequence[exp.Expression] = (),
    order: Sequence[exp.Expression] = (),
) -> exp.Window:
    """``function OVER ([PARTITION BY ...] [ORDER BY ...])``."""
    return exp.Window(
        this=function, partition_by=list(partition) or None,
        order=exp.Order(expressions=[exp.Ordered(this=o) for o in order]) if order else None,
    )


def _dense_rank(partition: Sequence[exp.Expression] = (), order: Sequence[exp.Expression] = ()) -> exp.Window:
    return _over(call("DENSE_RANK"), partition, order)


def _flag(condition: exp.Expression) -> exp.Case:
    """``CASE WHEN condition THEN 1 ELSE 0 END``."""
    return case_when(condition, number(1), number(0))


def _is_null(node: exp.Expression) -> exp.Is:
    return exp.Is(this=node, expression=exp.Null())


def _not_null(node: exp.Expression) -> exp.Not:
    return exp.Not(this=_is_null(node))


def _all(conditions: Sequence[exp.Expression]) -> exp.Expression:
    return reduce(lambda left, right: exp.And(this=left, expression=right), conditions)


def _greatest(nodes: Sequence[exp.Expression]) -> exp.Expression:
    """The one node itself, or ``GREATEST(...)`` of several."""
    return nodes[0] if len(nodes) == 1 else exp.Greatest(this=nodes[0], expressions=list(nodes[1:]))


def _spread(column: str, partition: Sequence[str]) -> exp.NEQ:
    """``MIN(column) OVER (PARTITION BY ...) <> MAX(column) OVER (PARTITION BY ...)``."""
    return not_equal(
        _over(exp.Min(this=_col(column)), _cols(partition)),
        _over(exp.Max(this=_col(column)), _cols(partition)), spelling="<>",
    )


def _values_spread(value: str, column: str) -> exp.Case:
    """``value`` is set and its rows' ``column`` differ (it occurs under two parents)."""
    return _flag(exp.And(this=_not_null(_col(value)), expression=_spread(column, [value])))


def _subquery(node: exp.Expression, alias: str | exp.Identifier) -> exp.Subquery:
    return exp.Subquery(this=node, alias=exp.TableAlias(this=exp.to_identifier(alias)))


def _select(items: Sequence[exp.Expression], source: exp.Expression, alias: str | exp.Identifier) -> exp.Select:
    return exp.Select(expressions=list(items)).from_(_subquery(source, alias), copy=False)


def _named(node: exp.Expression, name: str) -> exp.Alias:
    return exp.Alias(this=node, alias=exp.to_identifier(name))


def positioned_members_sql(
    members_sql: str, keys: Sequence[str], *, date_below: bool = False,
    ordinal_levels: Iterable[int] = (),
) -> str:
    """Add each member's position inside its parent, level by level.

    The one place that decides where a member stands for a same-place
    comparison (previous quarter, month or week). A date hierarchy has a top
    level that never repeats and, below it, a pattern that repeats. The
    position of a member of level ``i`` is learned from the whole member
    list. Parents of the same kind are the parents with the same position
    path below the top level (for the level directly under the top: every
    top member, pooled).

    Order of the pooled values. A value's place inside one parent is its
    order by date among that parent's members (``o<i>``). A parent that is cut
    short at its start shows a value too early, never too late, so the value's
    place in the pool is the largest place it has under any parent of the
    kind (``x<i>``); two different values with the same largest place are told
    apart by the earliest date either holds (``n<i>``). The rank over
    (``x<i>``, ``n<i>``) is ``p<i>``. The pooled value is the level's identity
    (``_identities``); a declared identity always pools. Where no undeclared
    child value repeats across parents, declared year/quarter/month/week
    levels use their date ordinal inside equal-width parents of a kind
    instead: a globally unique key identifies a member, not its relative
    position. Unequal-width parents, and other levels whose values never
    repeat, cannot establish a place and carry an undefined-position flag
    (``a<i>``), as does a member whose identity is unknown; such a member gets
    a label no other member shares. Keys are never ordered.

    ``date_below``: the last key is the date itself, placed below the
    hierarchy's lowest level. A date never repeats, so it has no place in a
    pool of values. When no member of the lowest level holds two dates
    anywhere in the member list, the date and that member are the same
    period under two names, and the date takes the one position there is.
    Otherwise the date keeps the rank its value has, which no other date
    shares, and its place is undefined.
    """
    node = _positioned(fragment(members_sql), list(keys) + ["first_date"], keys, date_below, ordinal_levels)[0]
    return render(node)


def _level(
    source: exp.Expression, alias: str, columns: list[str], added: dict[str, exp.Expression],
) -> tuple[exp.Select, list[str]]:
    """One more level over ``source``: its columns by name, plus ``added``.

    Re-project the known columns by name under the source alias so this
    level exposes exactly the requested columns and additions.
    """
    carried = [_col(column, alias) for column in columns]
    extra = [_named(expression, name) for name, expression in added.items()]
    return _select(carried + extra, source, alias), columns + list(added)


def _positioned(
    members: exp.Expression, columns: list[str], keys: Sequence[str], date_below: bool,
    ordinal_levels: Iterable[int] = (), identities: Sequence[str] | None = None,
    declared: Iterable[int] = (),
) -> tuple[exp.Expression, list[str]]:
    ordinal_levels = frozenset(ordinal_levels)
    declared = frozenset(declared)
    # The pooled value of each level: its identity column when the caller
    # computed one (``_identities``), else the key itself.
    pooled = list(identities) if identities is not None else list(keys)
    levels = range(1, len(keys))
    if not levels:
        return members, columns
    first_date = lambda: _col("first_date")  # noqa: E731
    node, columns = _level(members, "t", columns, {
        f"f{i}": _over(exp.Min(this=first_date()), _cols(keys[: i + 1])) for i in levels
    })
    node, columns = _level(node, "t", columns, {
        f"r{i}": _over(exp.Min(this=first_date()), _cols(keys[:i])) for i in levels
    })
    node, columns = _level(node, "t", columns, {
        f"o{i}": _dense_rank(_cols(keys[:i]), [_col(f"f{i}")]) for i in levels
    })
    node, columns = _level(node, "t", columns, {
        f"c{i}": _over(exp.Max(this=_col(f"o{i}")), _cols(keys[:i])) for i in levels
    })
    # Each deeper level uses the established relative parent path, including
    # positions whose unique keys were aligned by date ordinal.
    for i in levels:
        kind = [f"p{j}" for j in range(1, i)]
        pool = kind + [pooled[i]]
        node, columns = _level(node, "t", columns, {
            f"x{i}": _over(exp.Max(this=_col(f"o{i}")), _cols(pool)),
            f"n{i}": _over(exp.Min(this=_col(f"f{i}")), _cols(pool)),
            f"s{i}": _values_spread(pooled[i], f"r{i}"),
        })

        def shared(i=i):
            return exp.GT(this=_over(exp.Max(this=_col(f"s{i}"))), expression=number(0))

        def comparable(i=i, kind=kind):
            return exp.EQ(
                this=_over(exp.Min(this=_col(f"c{i}")), _cols(kind)),
                expression=_over(exp.Max(this=_col(f"c{i}")), _cols(kind)),
            )

        def unknown(i=i):
            # A declared identity that is empty, inconsistent or outside its key
            # format (``u<i>``), or an empty key, is unknown.
            return exp.EQ(this=_col(f"u{i}"), expression=number(1)) if i in declared else _is_null(_col(keys[i]))

        rank = _dense_rank(_cols(kind), [_col(f"x{i}"), _col(f"n{i}")])
        widest = lambda i=i: exp.EQ(this=_over(exp.Max(this=_col(f"o{i}"))), expression=number(1))  # noqa: E731
        if date_below and i == len(keys) - 1:
            rank = case_when(widest(), number(1), rank)
            undefined = case_when(widest(), number(0), number(1))
        elif i in declared:
            undefined = _flag(unknown())
        elif i in ordinal_levels:
            rank = case_when(
                exp.And(this=exp.Not(this=paren(shared())), expression=paren(comparable())),
                _col(f"o{i}"), rank,
            )
            undefined = _flag(exp.Or(this=unknown(), expression=paren(exp.And(
                this=exp.Not(this=paren(shared())), expression=exp.Not(this=paren(comparable())),
            ))))
        else:
            undefined = _flag(exp.Or(this=unknown(), expression=exp.Not(this=paren(shared()))))
        rank = case_when(unknown(), exp.Neg(this=_dense_rank(order=[_col(f"f{i}")])), rank)
        node, columns = _level(node, "t", columns, {f"p{i}": rank, f"a{i}": undefined})
    return node, columns


def _identities(
    plan: PeriodPlan, members: exp.Expression, columns: list[str], keys: Sequence[str],
) -> tuple[exp.Expression, list[str]]:
    """Each path level's identity ``i<j>`` and whether it is unknown ``u<j>``.

    For levels 1..depth-1, the first that applies: the comparison value (the
    member's ``cv<j>``; unknown when empty, or when the member's rows disagree);
    the month a declared key format names (``month_identity_node``; unknown for a
    key outside the form); the date below the lowest level, which is its
    member's only period when every lowest member holds one date; the key,
    known once some key value of the level occurs under two different parents.
    The observation never chooses a pair: identity values are compared for
    equality only.
    """
    depth = len(keys)
    levels = range(1, depth)
    if not levels:
        return members, columns
    last = depth - 1

    def natural(j: int) -> bool:
        return (j not in plan.identity_fields and j not in plan.identity_formats
                and not (plan.date_below and j == last))

    basis = {}
    for j in levels:
        basis[f"lineage{j}"] = _dense_rank(order=_cols(keys[:j + 1]))
        if plan.date_below and j == last:
            basis[f"dc{j}"] = _over(exp.Count(this=exp.Star()), _cols(keys[:j]))
        elif natural(j):
            basis[f"rp{j}"] = _over(exp.Min(this=_col("first_date")), _cols(keys[:j]))
    node = members
    if basis:
        node, columns = _level(node, "t", columns, basis)
    values = {}
    for j in levels:
        path = keys[: j + 1]
        if j in plan.identity_fields:
            def first(j=j, path=path):
                return _over(exp.Min(this=_col(f"cv{j}")), _cols(path))
            low = _over(exp.Max(this=_col(f"cvn{j}")), _cols(path))
            high = _over(exp.Max(this=_col(f"cvx{j}")), _cols(path))
            values[f"i{j}"] = first()
            values[f"v{j}"] = _flag(exp.Or(
                this=exp.Or(this=exp.GT(this=low, expression=number(0)), expression=_is_null(first())),
                expression=not_equal(first(), high, spelling="<>"),
            ))
        elif j in plan.identity_formats:
            values[f"i{j}"] = month_identity_node(plan.identity_formats[j], _col(keys[j]))
        elif plan.date_below and j == last:
            values[f"i{j}"] = number(1)
            values[f"v{j}"] = case_when(
                exp.EQ(this=_over(exp.Max(this=_col(f"dc{j}"))), expression=number(1)), number(0), number(1),
            )
        else:
            values[f"i{j}"] = _col(keys[j])
            values[f"e{j}"] = _values_spread(keys[j], f"rp{j}")
    node, columns = _level(node, "t", columns, values)
    flags = {}
    for j in levels:
        flags[f"d{j}"] = _flag(_spread(f"lineage{j}", [*keys[:j], f"i{j}"]))
        if f"v{j}" in values:
            flags[f"u{j}"] = _col(f"v{j}")
        elif j in plan.identity_formats:
            flags[f"u{j}"] = _flag(_is_null(_col(f"i{j}")))
        else:
            flags[f"u{j}"] = _flag(exp.Or(
                this=_is_null(_col(f"i{j}")),
                expression=exp.EQ(this=_over(exp.Max(this=_col(f"e{j}"))), expression=number(0)),
            ))
    return _level(node, "t", columns, flags)


def undefined_column(plan: PeriodPlan) -> str:
    distance = plan.n if plan.kind == "cagr" and plan.n is not None else 1
    return f"undefined{plan.reference}" + (f"n{distance}" if distance != 1 else "")


def calendar_position(plan: PeriodPlan) -> exp.Expression:
    """Bind the shared window index to the persona map's own member keys."""
    calendar = plan.calendar
    unit = plan.units[-1] if plan.units else None
    direct_date = plan.date_below or plan.path[-1].name == plan.date_dimension.name
    if direct_date:
        unit = "day"
    elif (calendar not in CALENDAR_TYPES
          or (calendar == "fiscal" and plan.fiscal_start not in range(1, 13))
          or (calendar == "iso_week" and unit not in {"year", "week", "day"})
          or (unit == "week" and calendar not in {"iso_week", "retail_445"})):
        raise SemanticBindingError(
            f"Rolling windows on {plan.hierarchy_name!r} need a published calendar "
            "with a supported period level. Publish the calendar or group by the date."
        )
    columns = {}
    if calendar in ("retail_445", "hijri"):
        columns = {key: f"k{i}" for i, key in enumerate(plan.units)}
    # The shared week index starts on Monday. NRF weeks start on Sunday.
    date = _col("first_date")
    if calendar == "retail_445" and unit == "week":
        date = exp.Add(this=exp.cast(date, "date"), expression=number(1))
    try:
        return window_period_index_expression(VariantBinding(
            base_expression="", fact_date_column=render(date), calendar_alias="z",
            calendar_columns=columns, calendar_type=calendar,
            fiscal_year_start_month=plan.fiscal_start,
            time_grain="half" if unit == "half_year" else unit,
        ))
    except VariantSqlError as exc:
        raise SemanticBindingError(
            f"Rolling windows on {plan.hierarchy_name!r} need a published calendar "
            "with a supported period level."
        ) from exc


def cell_position_sql(
    plan: PeriodPlan, rows_sql: str, references: Iterable[int],
    counterparts: Iterable[int] | None = None, identity_references: Iterable[int] = (),
    identity_distances: Iterable[tuple[int, int]] = (),
    window_index: exp.Expression | None = None,
) -> str:
    """One row per report period cell: its member's order and counterparts.

    ``rows_sql`` is the persona model query from ``member_rows_statement``.
    Output columns: ``k<i>`` for each report period field (index in the path),
    ``members`` (how many members the cell holds), ``seq`` (order of the
    member in its level, by first date) and, for each reference level ``p``:
    ``ref<p>`` (order of the reference ancestor; empty when an
    ancestor key or a report key is empty), ``pos<p>`` (the label of the
    member's path below that ancestor), ``cp<p>`` (the ``seq`` of the member
    with that label under the previous reference member), ``undefined<p>``
    (above 0 when that counterpart cannot be established, or when the cell's
    member or that counterpart shares its label with another member of the
    same reference member). Compound growth with a longer distance carries
    the equivalent ``undefined<p>n<distance>`` for its selected pair.

    ``identity_references``: reference levels of comparisons with the previous
    year. Their label is the identity path of every level below
    (``_identities``), independent of places, counts and gaps. Other counterpart
    references use the same-place labels of ``_positioned``. Ambiguity belongs
    to a pair: a reference member holding two members with one label makes the
    comparisons that start from or read those members undefined, and a pair of
    other reference members with that label is still matched.
    """
    depth = len(plan.path)
    date_name = plan.date_dimension.name
    keys = [f"k{i}" for i in range(depth)]
    source = identifier_node(MAP_SOURCE_ALIAS, strip_existing=False)
    at_source = lambda name: _field(name, source.copy())  # noqa: E731
    projected = [_named(at_source(dim.name), key) for dim, key in zip(plan.path, keys)]
    fields = sorted(plan.identity_fields.items())
    rows: exp.Expression = fragment(rows_sql)
    if fields:
        # Rank the native values before reducing a member. The labels preserve
        # equality, including Boolean/UUID values on sources without MIN/MAX
        # for those types. Dates, member counts and order never supply identity.
        labels = [_named(_dense_rank(order=[at_source(dim.name)]), f"cv_rank{i}") for i, dim in fields]
        rows = _select([exp.Column(this=exp.Star(), table=source.copy()), *labels], rows, source.copy())
    declared_values = []
    for i, dim in fields:
        declared_values += [
            _named(exp.Min(this=_col(f"cv_rank{i}", source.copy())), f"cv{i}"),
            _named(exp.Max(this=_col(f"cv_rank{i}", source.copy())), f"cvx{i}"),
            _named(exp.Sum(this=_flag(_is_null(at_source(dim.name)))), f"cvn{i}"),
        ]
    members = _select(
        [*projected, _named(exp.Min(this=at_source(date_name)), "first_date"), *declared_values],
        rows, source.copy(),
    ).where(_not_null(at_source(date_name)), copy=False).group_by(
        *[at_source(dim.name) for dim in plan.path], copy=False,
    )
    references = sorted(set(references))
    columns = keys + ["first_date"] + [
        column for i, _ in fields for column in (f"cv{i}", f"cvx{i}", f"cvn{i}")
    ]
    # Positions are worked out only for the reference levels a counterpart is
    # asked at; a running total needs the order of the members alone.
    counterparts = set(references if counterparts is None else counterparts)
    identity_refs = set(identity_references) & counterparts
    place_refs = counterparts - identity_refs
    if counterparts:
        members, columns = _identities(plan, members, columns, keys)
    if place_refs:
        members, columns = _positioned(
            members, columns, keys, plan.date_below, plan.ordinal_levels,
            identities=[keys[0]] + [f"i{i}" for i in range(1, depth)],
            declared=set(plan.identity_fields) | set(plan.identity_formats),
        )
    # A member whose path down to the reference level has an empty key has no
    # established reference member. A missing report key below that reference
    # does not erase the known ancestor position: the undefined identity flag
    # still gives the child a unique label, so it cannot pair or compare, while
    # the public explanation can distinguish it from a first reference member.
    cell_keys = sorted({keys[i] for i in plan.report_levels.values()})
    ancestors, columns = _level(members, "m", columns, {
        f"rf{p}": case_when_only(
            _all([_not_null(_col(key)) for key in keys[: p + 1]]),
            _over(exp.Min(this=_col("first_date")), _cols(keys[: p + 1])),
        )
        for p in references
    })
    ranks = {"seq": _dense_rank(order=[_col("first_date")])}
    for p in references:
        ranks[f"ref{p}"] = case_when_only(
            _not_null(_col(f"rf{p}")),
            _dense_rank(order=[_flag(_is_null(_col(f"rf{p}"))), _col(f"rf{p}")]),
        )
        below = list(range(p + 1, depth)) if p in counterparts else []
        if below and p in identity_refs:
            known = _all([exp.EQ(this=_col(f"u{i}"), expression=number(0)) for i in below])
            ranks[f"pos{p}"] = case_when(
                known, _dense_rank(order=_cols(f"i{i}" for i in below)),
                exp.Neg(this=_dense_rank(order=[_col("first_date")])),
            )
        elif below:
            ranks[f"pos{p}"] = _dense_rank(order=_cols(f"p{i}" for i in below))
        else:
            ranks[f"pos{p}"] = number(1)
    positions, columns = _level(ancestors, "a", columns, ranks)
    # How many members of one reference member carry the label: above 1 the
    # pair that starts from or reads them is ambiguous.
    groups = {}
    for p in references:
        if p in counterparts:
            duplicates = _cols(f"d{i}" for i in range(p + 1, depth))
            ambiguous_path = _greatest(duplicates) if duplicates else number(0)
            groups[f"g{p}"] = exp.Greatest(
                this=_over(exp.Count(this=exp.Star()), _cols([f"ref{p}", f"pos{p}"])),
                expressions=[exp.Add(this=number(1), expression=ambiguous_path)],
            )
    if groups:
        positions, columns = _level(positions, "g", columns, groups)
    paired_columns = {}
    for p in references:
        if p not in counterparts:
            paired_columns[f"cp{p}"] = exp.Cast(
                this=exp.Null(), to=exp.DataType(this=exp.DataType.Type.USERDEFINED, kind="INTEGER"),
            )
            continue

        def ordered(function: exp.Expression, p=p) -> exp.Window:
            return _over(function, [_col(f"pos{p}")], [_col(f"ref{p}"), _col("seq")])

        def previous(p=p, ordered=ordered):
            return exp.EQ(
                this=ordered(exp.Lag(this=_col(f"ref{p}"))),
                expression=exp.Sub(this=_col(f"ref{p}"), expression=number(1)),
            )

        paired_columns[f"cp{p}"] = case_when_only(previous(), ordered(exp.Lag(this=_col("seq"))))
        paired_columns[f"amb{p}"] = _flag(exp.Or(
            this=exp.GT(this=_col(f"g{p}"), expression=number(1)),
            expression=paren(exp.And(
                this=previous(),
                expression=exp.GT(this=ordered(exp.Lag(this=_col(f"g{p}"))), expression=number(1)),
            )),
        ))
    distances = sorted(set(identity_distances))
    targeted = positions
    for p, distance in distances:
        # One map serves every operation on the hierarchy. Compound growth
        # checks only its current and selected earlier year, not other years
        # that happen to carry the identity. Each (year, place) group is read
        # once and joined, so the check is one pass on every source
        # (Bug-11375: a correlated lookup re-read the members per row).
        name = f"amb{p}n{distance}"
        target = f"t{p}n{distance}"
        group = _select(
            [_col(f"ref{p}", "s"), _col(f"pos{p}", "s"), _named(exp.Max(this=_col(f"g{p}", "s")), "g")],
            positions.copy(), "s",
        ).group_by(_col(f"ref{p}", "s"), _col(f"pos{p}", "s"), copy=False)
        on = exp.And(
            this=exp.EQ(
                this=_col(f"ref{p}", target),
                expression=exp.Sub(this=_col(f"ref{p}", "r"), expression=number(distance)),
            ),
            expression=exp.EQ(this=_col(f"pos{p}", target), expression=_col(f"pos{p}", "r")),
        )
        targeted = _select(
            [*[_col(column, "r") for column in columns], _named(_flag(exp.Or(
                this=exp.GT(this=_col(f"g{p}", "r"), expression=number(1)),
                expression=exp.GT(this=_col("g", target), expression=number(1)),
            )), name)],
            targeted, "r",
        ).join(_subquery(group, target), on=on, join_type="LEFT", copy=False)
        columns = columns + [name]
    paired, columns = _level(targeted, "r", columns, paired_columns)
    per_cell = [_named(exp.Count(this=exp.Star()), "members"), _named(exp.Min(this=_col("seq")), "seq")]
    if window_index is not None:
        slot = case_when_only(_all([_not_null(_col(key)) for key in keys]), window_index)
        per_cell.append(_named(exp.Min(this=slot), "slot"))
    for p in references:
        per_cell += [_named(exp.Min(this=_col(f"{column}{p}")), f"{column}{p}") for column in ("ref", "pos", "cp")]
        if p in counterparts:
            flag = "u" if p in identity_refs else "a"
            unknown = _cols([f"{flag}{i}" for i in range(p + 1, depth)] + [f"amb{p}"])
            per_cell.append(_named(exp.Max(this=_greatest(unknown)), f"undefined{p}"))
        else:
            per_cell.append(_named(number(0), f"undefined{p}"))
    for p, distance in distances:
        flags = _cols([f"u{i}" for i in range(p + 1, depth)] + [f"amb{p}n{distance}"])
        per_cell.append(_named(exp.Max(this=_greatest(flags)), f"undefined{p}n{distance}"))
    # Never feed a collapsed multi-member cell into a neighbouring window.
    for item in per_cell[2:]:
        item.set("this", case_when_only(
            exp.EQ(this=exp.Count(this=exp.Star()), expression=number(1)), item.this,
        ))
    own = [_col(key, "z") for key in cell_keys]
    statement = _select([*own, *per_cell], paired, "z").group_by(
        *[_col(key, "z") for key in cell_keys], copy=False,
    )
    return render(statement)
