"""Time comparisons as an outer level over the persona model query.

The flat source statement carries a placeholder
``TESSALLITE_PERIOD('<token>', <base aggregate>)`` wherever a time comparison
is read. ``layer_period_operations`` turns that statement into::

    SELECT <the report's columns, each comparison as an operation>
    FROM (<persona model query at the report's grain: base values>) AS cells
    LEFT JOIN (<member order of the report's period fields>) AS positions ...

The inner statement is the model query the persona sees (same joins, filters,
grouping; row security lands inside it). Nothing is spliced into it except
private output columns. A running distinct count whose reference level is
not read with the rows takes each row's reference position from the same
period map, joined by the row layer over the persona rows
(``_row_references``, ``calendar_support.layer_semi_additive``). Every
comparison is one of three operations on the
members of a hierarchy level (``rewrite.period_map``):

1. running total inside a parent member (to date);
2. the counterpart inside the previous parent member (prior period, growth):
   the member with the same identity path for a comparison with the previous
   year, the member at the same place for the previous quarter, month or week;
3. a window over neighbouring members (previous, next, trailing, moving).

Order and counterparts come from the member list. A rolling window
measures distance on the published calendar.

The outer levels are built as SQLGlot nodes (Bug-5173). The cells statement,
the period maps and a selection's predicate arrive as SQL text from their own
builders and stay opaque leaves. The whole statement renders once with the
PostgreSQL generator that already renders the report's own expressions, so
those keep their spelling.
"""
from __future__ import annotations

from dataclasses import dataclass
from functools import reduce
from typing import Callable, Mapping

import sqlglot
from sqlglot import exp

from shared.connector_qualify import identifier_node
from shared.schemas.measure_formats import (
    TIME_VARIANT_DEFAULT_MOVING_AVG_N,
    TIME_VARIANT_DEFAULT_TRAILING_N,
)
from shared.semantic.sql_nodes import call, fragment, number, paren, render, rows_frame, window
from src.ir.logical_query import (
    SemanticBindingError,
    UnsupportedSQL,
)
from src.rewrite.calendar_support import (
    PERIOD_REFERENCE_PLACEHOLDER,
    _is_sa_placeholder,
    layer_semi_additive,
)
from src.rewrite.period_composition import PeriodComposition
from src.rewrite.period_map import PeriodPlan, undefined_column

PERIOD_PLACEHOLDER = "TESSALLITE_PERIOD"
# Private output column: how many members the row's period cell holds. The
# execute path explains mixed cells and removes this column.
MIXED_MEMBERS_PREFIX = "_period_members__"
# Private output column of a report whose periods are chosen by a filter:
# above 1 when the chosen periods give a comparison no defined set of rows.
SELECTION_PREFIX = "_period_selection__"
# An unknown or ambiguous descendant identity cannot establish a counterpart.
# Distinguish that from a known identity whose earlier member is missing.
# A comparison that reads such a counterpart is empty; the rest of the report
# is kept, and the execute path explains the empty values and removes the column.
CORRESPONDENCE_PREFIX = "_period_correspondence__"
UNPROVEN_COUNTERPART_NOTE = (
    "Some comparison cells are empty because the selected periods cannot be matched "
    "to a single member, an unbroken run or a reliable counterpart. Other figures keep their values."
)

_RUNNING = {"ytd", "qtd", "mtd", "wtd", "period_to_date"}
_COUNTERPART = {
    "prior_year", "prior_quarter", "prior_month", "prior_week",
    "same_period_last_year", "yoy_growth", "yoy_growth_pct", "cagr",
}
# Kinds that read a counterpart under an earlier parent member.
_READS_COUNTERPART = _COUNTERPART | {"ytd_prior_year"}
ROLLUP_LATTICE_REFUSAL = (
    "A rollup lattice cannot carry a time comparison: each grouping "
    "set has its own periods."
)
_CELLS = "tess_cells"
_SELECTED = "tess_selected"
_MEMBERS = "tess_members"
_AGGREGATES = {"SUM": exp.Sum, "MIN": exp.Min, "MAX": exp.Max, "AVG": exp.Avg}


@dataclass(frozen=True)
class PeriodSelection:
    """Periods chosen by filters on period fields the report does not show.

    ``names`` are those fields. ``predicate`` renders the filters over the
    member list, given the column that holds each field.
    """

    names: frozenset
    predicate: Callable[[Mapping[str, str]], str]


def period_placeholder(token: str, base_sql: str) -> str:
    return render(call(PERIOD_PLACEHOLDER, exp.Literal.string(token), fragment(base_sql)))


def period_reference_placeholder(token: str) -> str:
    """A row-level value: the period map's reference position (``ref<p>``)
    of the row's period, for the plan ``token``. The row layer resolves it
    (``_row_references``)."""
    return render(call(PERIOD_REFERENCE_PLACEHOLDER, exp.Literal.string(token)))


def _is_placeholder(node: exp.Expression) -> bool:
    return isinstance(node, exp.Anonymous) and str(node.name).upper() == PERIOD_PLACEHOLDER


def _row_references(inner: exp.Select, layer: "_Layer") -> dict[str, tuple]:
    """Per plan token of a reference placeholder in the cells statement
    ``inner``: how the row layer joins the plan's period map to the rows.

    The map is joined on the report's period fields, exactly as the cells are
    joined to it, and the placeholder becomes its ``ref<p>``. The map holds
    one row per period cell, so the join keeps every row once. A row whose
    period has no member in the map gets no reference position.
    """
    references = {}
    for node in inner.find_all(exp.Anonymous):
        if str(node.name).upper() != PERIOD_REFERENCE_PLACEHOLDER:
            continue
        plan = layer.plans[node.expressions[0].this]
        index = layer.map_index.setdefault(plan.map_key, len(layer.map_index))
        references[plan.token] = (
            f"tess_row_positions_{index}", layer.maps[plan.map_key], f"ref{plan.reference}",
            [(plan.report_expressions[name], f"k{level}")
             for name, level in sorted(plan.report_levels.items())],
        )
    return references


# -- node helpers --------------------------------------------------------------


def _sql(node: exp.Expression) -> str:
    return node.sql(dialect="postgres")


def _field(table: str, name: str, *, quoted: bool = True) -> exp.Column:
    """``"table"."name"`` (``quoted``) or ``"table".name`` (a map column)."""
    column = identifier_node(name, strip_existing=False) if quoted else exp.Identifier(this=name, quoted=False)
    return exp.Column(this=column, table=identifier_node(table, strip_existing=False))


def _col(name: str) -> exp.Column:
    return _field(_CELLS, name)


def _alias(node: exp.Expression, name: str, *, quoted: bool = True) -> exp.Alias:
    alias = identifier_node(name, strip_existing=False) if quoted else exp.Identifier(this=name, quoted=False)
    return exp.Alias(this=node, alias=alias)


def _relation(body: exp.Expression | str, alias: str) -> exp.Subquery:
    """``(<body>) AS "alias"``; SQL text from another builder is an opaque leaf."""
    return exp.Subquery(
        this=fragment(body), alias=exp.TableAlias(this=identifier_node(alias, strip_existing=False)),
    )


def _all(parts: list[exp.Expression]) -> exp.Expression | None:
    return reduce(lambda left, right: exp.And(this=left, expression=right), parts) if parts else None


def _any(parts: list[exp.Expression]) -> exp.Expression:
    return reduce(lambda left, right: exp.Or(this=left, expression=right), parts)


def _case(condition: exp.Expression, then: exp.Expression, otherwise: exp.Expression | None = None) -> exp.Case:
    """``CASE WHEN c THEN x [ELSE y] END``; no ELSE when ``otherwise`` is None."""
    return exp.Case(ifs=[exp.If(this=condition, true=then)], default=otherwise)


def _is_null(node: exp.Expression) -> exp.Is:
    return exp.Is(this=node.copy(), expression=exp.Null())


def _minus(node: exp.Expression, amount: int | exp.Expression) -> exp.Sub:
    return exp.Sub(this=node.copy(), expression=number(amount) if isinstance(amount, int) else amount)


def _plus(node: exp.Expression, amount: int | exp.Expression) -> exp.Add:
    return exp.Add(this=node.copy(), expression=number(amount) if isinstance(amount, int) else amount)


def _div(numerator: exp.Expression, denominator: exp.Expression) -> exp.Div:
    """PostgreSQL's own ``/``: the generator then writes no float cast."""
    return exp.Div(this=numerator, expression=denominator, typed=True, safe=False)


def _ratio(numerator: exp.Expression, denominator: exp.Expression) -> exp.Div:
    """``<numerator> * 1.0 / NULLIF(<denominator>, 0)``."""
    return _div(
        exp.Mul(this=numerator, expression=number("1.0")),
        exp.Nullif(this=denominator.copy(), expression=number(0)),
    )


def _greatest(first: int, values: list[exp.Expression]) -> exp.Greatest:
    return exp.Greatest(this=number(first), expressions=values)


def _growth(value: exp.Expression, start: exp.Expression, years: int) -> exp.Case:
    """Compound growth from ``start`` to ``value`` over ``years``."""
    empty = _any([
        _is_null(start),
        exp.LTE(this=start.copy(), expression=number(0)),
        exp.LT(this=value.copy(), expression=number(0)),
    ])
    rate = exp.Pow(
        this=_div(exp.Mul(this=value.copy(), expression=number("1.0")), start.copy()),
        expression=_div(number("1.0"), number(years)),
    )
    return _case(empty, exp.Null(), _minus(rate, 1))


def _change(value: exp.Expression, previous: exp.Expression) -> exp.Case:
    """Relative change from ``previous``; empty where there is none."""
    empty = _any([_is_null(previous), exp.EQ(this=previous.copy(), expression=number(0))])
    return _case(empty, exp.Null(), _ratio(paren(_minus(value, previous.copy())), previous))


def _completed_period(
    plan: PeriodPlan, base: exp.Expression,
    current: Callable[[exp.Expression], exp.Expression],
    shifted: Callable[[exp.Expression], exp.Expression],
) -> exp.Expression:
    """Complete each endpoint before comparing. Nested placeholders mark
    native statistics inside an as-written calculation, including row aggregates.
    """
    def endpoint(resolve):
        if not any(_is_placeholder(n) for n in base.find_all(exp.Anonymous)):
            return resolve(base)
        return paren(base.transform(
            lambda node: paren(resolve(node.expressions[1])) if _is_placeholder(node) else node
        ))

    prior = endpoint(shifted)
    if plan.kind == "cagr":
        return _growth(endpoint(current), prior, plan.n if plan.n is not None else 1)
    if plan.kind == "pct_change":
        return _change(endpoint(current), prior)
    if plan.kind in ("yoy_growth", "yoy_growth_pct"):
        difference = paren(exp.Sub(this=endpoint(current), expression=prior.copy()))
        return paren(_ratio(difference, prior)) if plan.kind == "yoy_growth_pct" else difference
    return prior


def _unproven(plan: PeriodPlan, at: Callable[[str], exp.Expression]) -> exp.Case:
    """Above 0 where ``plan`` reads a counterpart that cannot be established.

    ``at`` gives the position column of a name (``ref<p>``, ``undefined<p>``).
    Only a member that has an earlier parent member to
    compare with (``ref`` past the first, past ``n`` for CAGR) reads a
    counterpart. ``undefined`` holds the pair with the previous parent member;
    CAGR reads a member ``n`` parent members back; its map checks that pair.
    """
    p = plan.reference
    first = plan.n if plan.kind == "cagr" and plan.n is not None else 1
    undefined = at(undefined_column(plan))
    return _case(exp.GT(this=at(f"ref{p}"), expression=number(first)), undefined, number(0))


def _available(value: exp.Expression, unproven: exp.Expression) -> exp.Case:
    """The comparison's value, empty where its counterpart is not provable."""
    return _case(exp.GT(this=unproven, expression=number(0)), exp.Null(), value)


def _cells_statement(
    inner: exp.Select, layer: "_Layer", composition: PeriodComposition | None,
) -> str:
    """The cells relation: today's cells statement, or, with ``composition``,
    the composition's cells relation after recording that statement."""
    inner_sql = inner.sql(dialect="postgres")
    if composition is not None:
        relation = composition.cells_relation(
            inner_sql, {name: text for text, name in layer.inner.items()},
        )
        if not composition.capture_source:
            return relation
    return layer_semi_additive(inner_sql, _row_references(inner, layer))


def _cells_projection(tree: exp.Select, layer: "_Layer") -> exp.Select:
    """The persona statement projecting the layer's private inner columns."""
    inner = tree.copy()
    inner.set("distinct", None)
    inner.set("expressions", [
        _alias(layer.nodes[name].copy(), name) for name in layer.inner.values()
    ])
    return inner


class _Layer:
    def __init__(self, plans: Mapping[str, PeriodPlan], maps: Mapping[tuple, str]):
        self.plans = plans
        self.maps = maps
        self.inner: dict[str, str] = {}      # rendered expression -> private name
        self.nodes: dict[str, exp.Expression] = {}  # private name -> expression
        self.map_index: dict[tuple, int] = {}
        self.counterpart_cells: dict[tuple, str] = {}  # lookup -> private join aggregate

    def cell(self, node: exp.Expression | str) -> exp.Column:
        """Private inner column holding ``node``; returns the outer reference."""
        text = node if isinstance(node, str) else node.sql(dialect="postgres")
        name = self.inner.setdefault(text, f"__pc{len(self.inner)}")
        if name not in self.nodes:
            self.nodes[name] = sqlglot.parse_one(node, read="postgres") if isinstance(node, str) else node.copy()
        return _col(name)

    def position(self, plan: PeriodPlan, column: str) -> exp.Column:
        index = self.map_index.setdefault(plan.map_key, len(self.map_index))
        return _col(f"__pm{index}_{column}")

    def slice(self, plan: PeriodPlan) -> list[exp.Column]:
        return [self.cell(expression) for expression in plan.slice_expressions]

    # -- the three operations -------------------------------------------------

    def operation(self, plan: PeriodPlan, base: exp.Expression) -> exp.Expression:
        value = self.cell(base)
        kind = plan.kind
        seq = self.position(plan, "seq")
        slice_ = self.slice(plan)

        def over(function: exp.Expression, partition: list[exp.Expression], order: exp.Expression,
                 frame: exp.WindowSpec | None = None) -> exp.Window:
            return window(function, [part.copy() for part in partition], order.copy(),
                          frame.copy() if frame is not None else None)

        if kind in _RUNNING or kind == "ytd_prior_year":
            if plan.reference is None:
                raise SemanticBindingError(f"Measure {plan.measure_name!r} has no reference level.")
            ref = self.position(plan, f"ref{plan.reference}")
            parts = self._parts(base)
            if kind == "ytd_prior_year":
                return self._prior_to_date(plan, parts, slice_)
            partition = slice_ + [ref]
            to_date = rows_frame("UNBOUNDED")
            # A cell without an established reference member has no value.
            return _case(
                exp.Not(this=_is_null(ref)),
                self._combine(parts, lambda f: over(f, partition, seq, to_date)),
            )

        if kind in _COUNTERPART:
            ref = self.position(plan, f"ref{plan.reference}")
            pos = self.position(plan, f"pos{plan.reference}")
            partition = slice_ + [pos]
            if kind == "cagr":
                # Intermediate parents may have several members with this
                # identity. Find the start by its coordinates, never by a
                # bounded number of physical rows. The map proves this pair.
                years = plan.n if plan.n is not None else 1
                key = (plan.map_key, plan.reference, tuple(c.name for c in slice_), "cagr", years)
                name = self.counterpart_cells.setdefault(
                    (key, "MAX", value.name), f"__pp{len(self.counterpart_cells)}",
                )
                return _col(name)
            prior = _case(
                exp.EQ(this=over(exp.Lag(this=ref.copy()), partition, ref), expression=_minus(ref, 1)),
                over(exp.Lag(this=value.copy()), partition, ref),
            )
            return prior

        if kind in ("lag", "pct_change"):
            previous = _case(
                exp.EQ(this=over(exp.Lag(this=seq.copy()), slice_, seq), expression=_minus(seq, 1)),
                over(exp.Lag(this=value.copy()), slice_, seq),
            )
            return previous
        if kind == "lead":
            return _case(
                exp.EQ(this=over(exp.Lead(this=seq.copy()), slice_, seq), expression=_plus(seq, 1)),
                over(exp.Lead(this=value.copy()), slice_, seq),
            )
        if kind in ("trailing_n", "last_n_periods", "moving_avg_n"):
            moving = kind == "moving_avg_n"
            default = TIME_VARIANT_DEFAULT_MOVING_AVG_N if moving else TIME_VARIANT_DEFAULT_TRAILING_N
            count = plan.n if plan.n is not None else default
            frame = rows_frame(max(count - 1, 0), kind="RANGE")
            slot = self.position(plan, "slot")
            function = exp.Avg if moving else exp.Sum
            return _case(exp.Not(this=_is_null(slot)), over(function(this=value), slice_, slot, frame))
        raise SemanticBindingError(f"Unknown time comparison {kind!r}.")

    def _parts(self, base: exp.Expression) -> tuple[str, list[exp.Column]]:
        """How a value over several members is rebuilt from per-member values."""
        if isinstance(base, exp.Avg):
            argument = base.this
            return ("avg", [self.cell(exp.Sum(this=argument.copy())), self.cell(exp.Count(this=argument.copy()))])
        if isinstance(base, (exp.Min, exp.Max)):
            return (base.sql_name().lower(), [self.cell(base)])
        return ("sum", [self.cell(base)])

    @staticmethod
    def _combine(parts: tuple[str, list[exp.Column]], over: Callable[[exp.Expression], exp.Window]) -> exp.Expression:
        how, columns = parts
        if how == "avg":
            return paren(_ratio(over(exp.Sum(this=columns[0])), over(exp.Sum(this=columns[1]))))
        function = exp.Sum if how == "sum" else _AGGREGATES[how.upper()]
        return over(function(this=columns[0]))

    def _prior_to_date(self, plan: PeriodPlan, parts, slice_: list[exp.Column]) -> exp.Expression:
        """To date inside the previous parent member, up to the counterpart."""
        how, columns = parts
        key = (plan.map_key, plan.reference, tuple(c.name for c in slice_), "to_date", 1)
        names = []
        for column in columns:
            function = "SUM" if how in ("sum", "avg") else how.upper()
            name = f"__pp{len(self.counterpart_cells)}"
            name = self.counterpart_cells.setdefault((key, function, column.name), name)
            names.append(_col(name))
        if how == "avg":
            return paren(_ratio(names[0], names[1]))
        return names[0]


def _projection_item(public: str, node: exp.Expression) -> exp.Expression:
    return _alias(node, public) if public else node


def layer_period_operations(
    pg_sql: str, plans: Mapping[str, PeriodPlan], maps: Mapping[tuple, str],
    selection: PeriodSelection | None = None,
    composition: PeriodComposition | None = None,
) -> str:
    """Layer the time-comparison placeholders of a flat statement.

    ``maps`` gives, per ``PeriodPlan.map_key``, the cell-position statement of
    ``period_map.cell_position_sql``. A statement without a placeholder gets
    only the semi-additive layering it had before. With ``selection`` the
    report's periods are the members its filters choose
    (``_layer_selected_periods``). With ``composition`` the cells are read
    from the composition's relation (``rewrite.period_composition``).
    """
    if PERIOD_PLACEHOLDER not in pg_sql.upper():
        return layer_semi_additive(pg_sql)
    tree = sqlglot.parse_one(pg_sql, read="postgres")
    if not isinstance(tree, exp.Select) or tree.args.get("with_"):
        raise SemanticBindingError("Cannot serve a time comparison in this statement shape.")
    group = tree.args.get("group")
    if group is not None and any(group.args.get(k) for k in ("grouping_sets", "cube", "rollup")):
        # Answered by the caller with one query per grain, like a balance.
        raise UnsupportedSQL(ROLLUP_LATTICE_REFUSAL)
    for key in ("where", "having", "group"):
        clause = tree.args.get(key)
        if clause is not None and any(_is_placeholder(n) for n in clause.find_all(exp.Anonymous)):
            raise SemanticBindingError(
                "A time comparison cannot be used as a row-level value or a "
                "grouping in this query."
            )

    layer = _Layer(plans, maps)
    if selection is not None:
        return _sql(_layer_selected_periods(tree, layer, selection, composition))

    def _has_placeholder(node: exp.Expression) -> bool:
        return _is_placeholder(node) or any(
            _is_placeholder(n) for n in node.find_all(exp.Anonymous)
        )

    def outer_node(node: exp.Expression) -> exp.Expression:
        """``node`` for the outer level: comparisons become operations, every
        other grouped value is read from a private column of the cells."""
        if _is_placeholder(node):
            plan = plans[node.expressions[0].this]
            value = _completed_period(
                plan, node.expressions[1], layer.cell, lambda stat: layer.operation(plan, stat),
            )
            if plan.kind in _READS_COUNTERPART:
                value = _available(value, _unproven(
                    plan, lambda name, plan=plan: layer.position(plan, name),
                ))
            return _case(exp.EQ(this=layer.position(plan, "members"), expression=number(1)), value)
        if not _has_placeholder(node):
            if node.find(exp.Column, exp.AggFunc, exp.Anonymous):
                return layer.cell(node)
            return node.copy()
        shell = node.copy()
        for key, value in node.args.items():
            target = shell.args.get(key)
            if isinstance(value, exp.Expression):
                target.replace(outer_node(value))
            elif isinstance(value, list):
                for original, part in zip(value, list(target)):
                    if isinstance(original, exp.Expression):
                        part.replace(outer_node(original))
        return shell

    projection: list[exp.Expression] = []
    for item in tree.expressions:
        value = item.this if isinstance(item, exp.Alias) else item
        projection.append(_projection_item(item.alias_or_name, outer_node(value)))

    used = {token for token in plans if any(
        _is_placeholder(n) and n.expressions[0].this == token for n in tree.find_all(exp.Anonymous)
    )}
    joins: list[exp.Join] = []
    joined_maps: set[int] = set()
    flat_positions: list[exp.Alias] = []
    for token in sorted(used):
        plan = plans[token]
        index = layer.map_index.setdefault(plan.map_key, len(layer.map_index))
        alias = f"tess_positions_{index}"
        if index in joined_maps:
            continue
        joined_maps.add(index)
        columns = ["members", "seq"]
        if any(other.rolling and other.map_key == plan.map_key for other in plans.values()):
            columns.append("slot")
        for other in plans.values():
            if other.map_key == plan.map_key and other.reference is not None:
                for prefix in ("ref", "pos", "cp", "undefined"):
                    column = f"{prefix}{other.reference}"
                    if column not in columns:
                        columns.append(column)
                if undefined_column(other) not in columns:
                    columns.append(undefined_column(other))
        plan_joins, placed = _join_positions(layer, plan, alias, columns)
        joins += plan_joins
        for column in columns:
            position = placed(column)
            if column == "seq":
                position = _case(exp.EQ(this=placed("members"), expression=number(1)), position)
            flat_positions.append(_alias(position, f"__pm{index}_{column}"))
        projection.append(_alias(_col(f"__pm{index}_members"), f"{MIXED_MEMBERS_PREFIX}{index}"))
        checks = [
            _unproven(other, lambda name, index=index: _col(f"__pm{index}_{name}"))
            for other in plans.values()
            if other.map_key == plan.map_key and other.kind in _READS_COUNTERPART
        ]
        if checks:
            projection.append(_alias(_greatest(0, checks), f"{CORRESPONDENCE_PREFIX}{index}"))

    cells_sql = _cells_statement(_cells_projection(tree, layer), layer, composition)
    # Each inner column is named explicitly (no star): the security audit
    # follows the asked period's key through plain re-projections only.
    joined = exp.Select(
        expressions=[_col(name) for name in layer.inner.values()] + flat_positions,
    ).from_(_relation(cells_sql, _CELLS), copy=False)
    joined.set("joins", joins or None)
    if layer.counterpart_cells:
        joined = _join_counterpart_cells(layer, joined, list(layer.inner.values()) + [
            p.alias for p in flat_positions
        ])
    outer = exp.Select(expressions=projection).from_(_relation(joined, _CELLS), copy=False)
    if tree.args.get("distinct"):
        outer.set("distinct", exp.Distinct())
    return _sql(outer)


def _rebuild(layer: _Layer, base: exp.Expression) -> tuple[str, list[exp.Column]]:
    """How the value of ``base`` over several cells is rebuilt from the cells.

    A sum and a count add up, an average is its sum over its count, a minimum
    and a maximum take the extreme. The running distinct count's per-member
    step adds up inside its parent member. Anything else (a distinct count, a
    semi-additive behaviour) has one cell's value only: ``single``.
    """
    inner = base.this if isinstance(base, exp.Filter) else base
    plain = not isinstance(base, exp.Filter)
    if isinstance(inner, exp.Avg) and plain:
        argument = inner.this
        return ("avg", [
            layer.cell(exp.Sum(this=argument.copy())),
            layer.cell(exp.Count(this=argument.copy())),
        ])
    if isinstance(inner, (exp.Min, exp.Max)):
        return (inner.sql_name().lower(), [layer.cell(base)])
    if isinstance(inner, exp.Sum):
        return ("sum", [layer.cell(base)])
    if isinstance(inner, exp.Count) and not isinstance(inner.this, exp.Distinct):
        return ("sum", [layer.cell(base)])
    if (isinstance(inner, exp.Anonymous) and plain and inner.expressions
            and getattr(inner.expressions[0], "this", None) == "count_distinct_period"):
        return ("sum", [layer.cell(base)])
    return ("single", [layer.cell(base)])


def _layer_selected_periods(
    tree: exp.Select, layer: _Layer, selection: PeriodSelection,
    composition: PeriodComposition | None = None,
) -> exp.Select:
    """The report's periods are the members its filters choose.

    A period field that is filtered and not shown (a report filter, a slicer,
    a Timeline range) chooses a set of members for each row of the report.
    Each value is the base measure, with its own aggregation, over a set of
    rows that follows from the chosen members:

    * an ordinary measure: the rows of the chosen members;
    * a counterpart kind: the rows of the chosen members' counterparts;
    * a to-date kind: the rows from the start of the parent member up to the
      last chosen member;
    * a neighbour kind: the rows of the chosen run of members, moved or
      extended; the chosen members must be an unbroken run.

    The persona model query is read once, grouped by the report's own fields
    and the chosen period fields (the cells). The chosen members come from the
    member list, so a counterpart is found whether or not the chosen member
    itself has rows for a report row. The private selection column is above 1
    when the chosen members give no defined set (a broken run for a neighbour
    kind; several members for a value that cannot be rebuilt from cells); the
    expression is NULL before ordering and pagination.
    """
    plans, maps = layer.plans, layer.maps
    used = sorted({
        n.expressions[0].this for n in tree.find_all(exp.Anonymous) if _is_placeholder(n)
    })
    plan = plans[used[0]]
    if any(plans[token].map_key != plan.map_key for token in used):
        raise SemanticBindingError(
            "The time comparisons on this report follow different hierarchies, "
            "and its periods are chosen only by a filter. Show the period on "
            "the report, or use time comparisons that follow one hierarchy."
        )
    index = layer.map_index.setdefault(plan.map_key, 0)

    def selected(column: str) -> exp.Column:
        return _field(_SELECTED, column, quoted=False)

    def member(column: str) -> exp.Column:
        return _field(_MEMBERS, column, quoted=False)

    def _norm(text: str) -> str:
        return sqlglot.parse_one(text, read="postgres").sql(dialect="postgres")

    shown = {
        _norm(plan.report_expressions[name]): level
        for name, level in plan.report_levels.items() if name not in selection.names
    }
    chosen = {
        _norm(plan.report_expressions[name])
        for name in plan.report_levels if name in selection.names
    }
    shown_levels = sorted(set(shown.values()))
    group_by: list[exp.Expression] = []

    def _group(reference: exp.Expression) -> exp.Expression:
        if _sql(reference) not in {_sql(g) for g in group_by}:
            group_by.append(reference)
        return reference.copy()

    for part in layer.slice(plan):
        _group(part)
    for level in shown_levels:
        _group(selected(f"k{level}"))

    seq = _col(f"__pm{index}_seq")
    last = exp.EQ(this=selected("seq"), expression=selected("last_seq"))
    current = exp.EQ(this=seq.copy(), expression=selected("seq"))
    conditions: list[exp.Expression] = [current]
    checks: list[exp.Expression] = []

    def _when(condition: exp.Expression, value: exp.Expression) -> exp.Case:
        if _sql(condition) not in {_sql(c) for c in conditions}:
            conditions.append(condition)
        return _case(condition.copy(), value.copy())

    def _fold(parts: tuple[str, list[exp.Column]], condition: exp.Expression) -> exp.Expression:
        how, columns = parts
        if how == "avg":
            return paren(_ratio(
                exp.Sum(this=_when(condition, columns[0])), exp.Sum(this=_when(condition, columns[1])),
            ))
        if how == "single":
            checks.append(exp.Max(this=selected("picked")))
            return exp.Max(this=_when(condition, columns[0]))
        function = exp.Sum if how == "sum" else _AGGREGATES[how.upper()]
        return function(this=_when(condition, columns[0]))

    def unbroken() -> exp.Case:
        run = _plus(_minus(exp.Max(this=selected("last_seq")), exp.Min(this=selected("first_seq"))), 1)
        return _case(exp.EQ(this=run, expression=exp.Max(this=selected("picked"))), number(1), number(2))

    def _and(*parts: exp.Expression) -> exp.Expression:
        return _all([part.copy() for part in parts])

    def _operation(plan_: PeriodPlan, base: exp.Expression) -> exp.Expression:
        kind, p = plan_.kind, plan_.reference
        parts = _rebuild(layer, base)
        if kind in _RUNNING or kind == "ytd_prior_year" or kind in _COUNTERPART:
            if p is None:
                raise SemanticBindingError(f"Measure {plan_.measure_name!r} has no reference level.")
            ref, pos = _col(f"__pm{index}_ref{p}"), _col(f"__pm{index}_pos{p}")
        if kind in _RUNNING:
            return _fold(parts, _and(
                last, exp.EQ(this=ref, expression=selected(f"ref{p}")),
                exp.LTE(this=seq, expression=selected("seq")),
            ))
        if kind == "ytd_prior_year":
            return _fold(parts, _and(
                last, exp.EQ(this=ref, expression=_minus(selected(f"ref{p}"), 1)),
                exp.LTE(this=seq, expression=selected(f"cp{p}")),
            ))
        if kind == "cagr":
            years = plan_.n if plan_.n is not None else 1
            start = _fold(parts, _and(
                exp.EQ(this=ref, expression=_minus(selected(f"ref{p}"), years)),
                exp.EQ(this=pos, expression=selected(f"pos{p}")),
            ))
            return start
        if kind in _COUNTERPART:
            prior = _fold(parts, exp.EQ(this=seq.copy(), expression=selected(f"cp{p}")))
            return prior
        if kind in ("lag", "pct_change", "lead"):
            checks.append(unbroken())
            step = _plus if kind == "lead" else _minus
            moved = _fold(parts, exp.EQ(this=seq.copy(), expression=step(selected("seq"), 1)))
            return moved
        if kind in ("trailing_n", "last_n_periods", "moving_avg_n"):
            moving = kind == "moving_avg_n"
            default = TIME_VARIANT_DEFAULT_MOVING_AVG_N if moving else TIME_VARIANT_DEFAULT_TRAILING_N
            count = plan_.n if plan_.n is not None else default
            run = _and(last, exp.Between(
                this=_col(f"__pm{index}_slot"),
                low=_minus(selected("first_slot"), max(count - 1, 0)), high=selected("slot"),
            ))
            if moving:
                checks.append(exp.Max(this=selected("picked")))
                return exp.Avg(this=_when(run, layer.cell(base)))
            checks.append(unbroken())
            return _fold(parts, run)
        raise SemanticBindingError(f"Unknown time comparison {kind!r}.")

    def _holds(node: exp.Expression, kinds: tuple) -> bool:
        return isinstance(node, kinds) or node.find(*kinds) is not None

    def _defined(value: exp.Expression, before: int) -> exp.Expression:
        # Validity belongs to this operand. Other measures keep their values.
        invalid = [exp.Max(this=selected("max_members")), *checks[before:]]
        return _case(exp.LTE(this=_greatest(1, invalid), expression=number(1)), value)

    def _outer(node: exp.Expression) -> exp.Expression:
        if _is_placeholder(node):
            plan_ = plans[node.expressions[0].this]
            before = len(checks)
            value = _completed_period(
                plan_, node.expressions[1],
                lambda stat: _fold(_rebuild(layer, stat), current),
                lambda stat: _operation(plan_, stat),
            )
            if plan_.kind in _READS_COUNTERPART:
                value = _available(value, exp.Max(this=_unproven(plan_, selected)))
            return _defined(value, before)
        text = node.sql(dialect="postgres")
        if text in shown:
            return selected(f"k{shown[text]}")
        if text in chosen:
            raise SemanticBindingError(
                "A period field that is only filtered cannot be shown as a value of this report."
            )
        if isinstance(node, (exp.AggFunc, exp.Filter, exp.WithinGroup)) or _is_sa_placeholder(node):
            # An ordinary value of the report: over the chosen members' rows.
            before = len(checks)
            value = _fold(_rebuild(layer, node), current)
            return _defined(value, before) if len(checks) > before else value
        if not _holds(node, (exp.Column,)):
            return node.copy()
        inside = [n.sql(dialect="postgres") for n in node.walk() if n is not node]
        if not _holds(node, (exp.AggFunc, exp.Anonymous)) and not any(
            t in shown or t in chosen for t in inside
        ):
            return _group(layer.cell(node))
        shell = node.copy()
        for key, value in node.args.items():
            target = shell.args.get(key)
            if isinstance(value, exp.Expression):
                target.replace(_outer(value))
            elif isinstance(value, list):
                for original, part in zip(value, list(target)):
                    if isinstance(original, exp.Expression):
                        part.replace(_outer(original))
        return shell

    projection: list[exp.Expression] = []
    for item in tree.expressions:
        value = item.this if isinstance(item, exp.Alias) else item
        projection.append(_projection_item(item.alias_or_name, _outer(value)))
    projection.append(_alias(exp.Max(this=selected("max_members")), f"{MIXED_MEMBERS_PREFIX}{index}"))
    projection.append(_alias(_greatest(1, checks) if checks else number(1), f"{SELECTION_PREFIX}{index}"))
    correspondence = [
        _unproven(other, selected)
        for other in layer.plans.values()
        if other.kind in _READS_COUNTERPART
    ]
    if correspondence:
        projection.append(_alias(
            exp.Max(this=_greatest(0, correspondence)), f"{CORRESPONDENCE_PREFIX}{index}",
        ))

    references = sorted({
        other.reference for other in plans.values()
        if other.map_key == plan.map_key and other.reference is not None
    })
    columns = ["members", "seq"] + [
        f"{prefix}{p}" for p in references
        for prefix in ("ref", "pos", "cp", "undefined")
    ]
    rolling = any(other.rolling for other in plans.values())
    if rolling:
        columns.append("slot")
    columns += sorted({undefined_column(other) for other in plans.values()
                       if other.reference is not None} - set(columns))
    joins, positions = _join_positions(layer, plan, f"tess_positions_{index}", columns)
    cells_sql = _cells_statement(_cells_projection(tree, layer), layer, composition)
    placed = [_alias(positions(column), f"__pm{index}_{column}") for column in columns]
    joined = exp.Select(
        expressions=[_col(name) for name in layer.inner.values()] + placed,
    ).from_(_relation(cells_sql, _CELLS), copy=False)
    joined.set("joins", joins)
    within = [member(f"k{level}") for level in shown_levels]

    def over_members(function: exp.Expression) -> exp.Window:
        return exp.Window(this=function, partition_by=[w.copy() for w in within] or None, over="OVER")

    predicate = selection.predicate({
        name: _sql(member(f"k{level}"))
        for name, level in plan.report_levels.items() if name in selection.names
    })
    picked = [member(f"k{level}") for level in shown_levels] + [
        member(column) for column in columns
    ] + [
        _alias(over_members(exp.Max(this=member("members"))), "max_members", quoted=False),
        _alias(over_members(exp.Max(this=member("seq"))), "last_seq", quoted=False),
        _alias(over_members(exp.Min(this=member("seq"))), "first_seq", quoted=False),
        _alias(over_members(exp.Count(this=exp.Star())), "picked", quoted=False),
    ]
    if rolling:
        picked.append(_alias(over_members(exp.Min(this=member("slot"))), "first_slot", quoted=False))
    chosen_members = exp.Select(expressions=picked).from_(
        _relation(maps[plan.map_key], _MEMBERS), copy=False,
    )
    if predicate:
        chosen_members.set("where", exp.Where(this=fragment(predicate)))
    outer = exp.Select(expressions=projection).from_(_relation(joined, _CELLS), copy=False)
    outer.set("joins", [exp.Join(
        this=_relation(chosen_members, _SELECTED), on=_any([paren(c) for c in conditions]),
    )])
    if group_by:
        outer.set("group", exp.Group(expressions=group_by))
    if tree.args.get("distinct"):
        outer.set("distinct", exp.Distinct())
    return outer


def _join_positions(
    layer: _Layer, plan: PeriodPlan, alias: str, columns: list[str],
) -> tuple[list[exp.Join], Callable[[str], exp.Expression]]:
    """Join each cell to its member of the plan's period map.

    A cell matches the member whose report keys equal its own, an empty key
    matching an empty key. A NULL-safe comparison cannot be hashed, so a large
    report would compare every cell with every member. The match is therefore
    made by two joins with the same result: plain equality for members whose
    keys are all set, and the NULL-safe comparison against only the members
    with an empty key. At most one of the two matches a cell. A report key
    that is the map's date has no empty member (the map keeps dated rows
    only), so it needs the first join alone.

    Returns the joins and, per map column, the cell's value of it.
    """
    levels = sorted(plan.report_levels.items())
    keys = [(layer.cell(plan.report_expressions[name]), f"k{level}") for name, level in levels]
    key_columns = list(dict.fromkeys(key for _, key in keys))
    map_sql = layer.maps[plan.map_key]

    def exact(column: str) -> exp.Column:
        return _field(alias, column, quoted=False)

    joins = [exp.Join(this=_relation(map_sql, alias), side="LEFT", on=_all([
        exp.EQ(this=cell.copy(), expression=exact(key)) for cell, key in keys
    ]))]
    date = str(getattr(plan.date_dimension, "id", plan.date_dimension.name))
    nullable = [
        f"k{level}" for _, level in levels
        if str(getattr(plan.path[level], "id", plan.path[level].name)) != date
    ]
    if not nullable:
        return joins, exact
    empty, members = f"{alias}_empty", "tess_empty_members"

    def member(column: str) -> exp.Column:
        return _field(members, column, quoted=False)

    def either(column: str) -> exp.Coalesce:
        return exp.Coalesce(this=exact(column), expressions=[_field(empty, column, quoted=False)])

    empty_members = exp.Select(
        expressions=[member(column) for column in key_columns + columns],
    ).from_(_relation(map_sql, members), copy=False)
    empty_members.set("where", exp.Where(this=_any([_is_null(member(key)) for key in nullable])))
    joins.append(exp.Join(this=_relation(empty_members, empty), side="LEFT", on=_all([
        exp.NullSafeEQ(this=cell.copy(), expression=_field(empty, key, quoted=False))
        for cell, key in keys
    ])))
    return joins, either


def _join_counterpart_cells(layer: _Layer, joined: exp.Select, columns: list[str]) -> exp.Select:
    """Add a prior-to-date total or a compound-growth starting cell.

    Aggregate each demanded counterpart separately, before the next join can
    multiply its rows. Plain slice equality permits a hash match. As in
    ``_join_positions``, the NULL-safe branch reads only NULL-bearing slices;
    the two branches cannot both match one report cell.
    """
    demands: dict[tuple, list[tuple[str, str, str]]] = {}
    for (key, function, private), name in layer.counterpart_cells.items():
        demands.setdefault(key, []).append((function, private, name))
    a, x, empty = "tess_a", "tess_x", "tess_x_empty"
    result = joined
    carried = list(columns)
    for (map_key, reference, slice_keys, kind, distance), statistics in demands.items():
        index = layer.map_index[map_key]
        ref, seq, cp = (f"__pm{index}_ref{reference}", f"__pm{index}_seq", f"__pm{index}_cp{reference}")
        pos = f"__pm{index}_pos{reference}"

        def condition(alias: str, comparison: type[exp.Binary]) -> exp.Expression:
            position = (
                exp.EQ(this=_field(alias, pos), expression=_field(a, pos))
                if kind == "cagr" else exp.LTE(this=_field(alias, seq), expression=_field(a, cp))
            )
            return _all([
                exp.EQ(this=_field(alias, ref), expression=_minus(_field(a, ref), distance)),
                position,
            ] + [comparison(this=_field(alias, key), expression=_field(a, key)) for key in slice_keys])

        joins = [exp.Join(this=_relation(joined.copy(), x), side="LEFT", on=condition(x, exp.EQ))]
        if slice_keys:
            own_source = "tess_nullable_cells"
            nullable = exp.Select(
                expressions=[_field(own_source, c) for c in columns],
            ).from_(_relation(joined.copy(), own_source), copy=False)
            nullable.set("where", exp.Where(this=_any([
                _is_null(_field(own_source, key)) for key in slice_keys
            ])))
            joins.append(exp.Join(
                this=_relation(nullable, empty), side="LEFT", on=condition(empty, exp.NullSafeEQ),
            ))
        sums = []
        for function, private, name in statistics:
            value: exp.Expression = _field(x, private)
            if slice_keys:
                value = exp.Coalesce(this=value, expressions=[_field(empty, private)])
            sums.append(_alias(_AGGREGATES[function](this=value), name))
        result = exp.Select(
            expressions=[_field(a, c) for c in carried] + sums,
        ).from_(_relation(result, a), copy=False)
        result.set("joins", joins)
        result.set("group", exp.Group(expressions=[_field(a, c) for c in carried]))
        carried.extend(name for _, _, name in statistics)
    return result




def _flag_values(row, flags: list, positions: list[int]) -> list:
    return [row.get(c) for c in flags] if isinstance(row, dict) else [row[i] for i in positions]


def unproven_counterpart_note(rows: list, columns: list) -> str | None:
    """Explain empty cells already decided by SQL before sorting or paging."""
    for prefix, threshold in (
        (MIXED_MEMBERS_PREFIX, 1), (SELECTION_PREFIX, 1), (CORRESPONDENCE_PREFIX, 0),
    ):
        flags = [c for c in columns if str(c).startswith(prefix)]
        positions = [columns.index(c) for c in flags]
        if flags and any(value is not None and value > threshold
                         for row in rows for value in _flag_values(row, flags, positions)):
            return UNPROVEN_COUNTERPART_NOTE
    return None


def settle_period_members(rows: list, columns: list) -> tuple[list, list]:
    """Remove private diagnostics without deriving a verdict from the page."""
    flags = [c for c in columns if str(c).startswith((
        MIXED_MEMBERS_PREFIX, SELECTION_PREFIX, CORRESPONDENCE_PREFIX,
    ))]
    if not flags:
        return rows, columns
    positions = [columns.index(c) for c in flags]
    kept = [c for c in columns if c not in flags]
    if rows and isinstance(rows[0], dict):
        rows = [{k: v for k, v in row.items() if k not in flags} for row in rows]
    else:
        rows = [type(row)(v for i, v in enumerate(row) if i not in positions) for row in rows]
    return rows, kept
