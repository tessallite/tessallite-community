"""Calendar / time-dimension support for the query rewriter.

Time-dimension detection, calendar binding resolution, calendar column mapping,
hierarchy calendar-rule lookup, the semi-additive grain rank, and semi-additive
aggregation rendering.

Extracted from query_rewriter.py (Phase 3 decomposition); behaviour-identical.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import sqlglot
from sqlglot import exp

from shared.aggregate_stats import is_aggregate_input
from shared.deploy_resolver_core import coerce_snapshot_column
from shared.connector_qualify import identifier_node
from shared.schemas.measure_kinds import is_semi_additive
from shared.semantic.calendar_types import normalize_calendar_type
from shared.semantic.field_compatibility import is_time_level
from shared.semantic.variant_date import SETTING_LABEL, default_date_reference
from src.ir.logical_query import (
    DeployedSnapshotUnavailableError,
    ModelNotDeployedError,
    SemanticBindingError,
    UnsupportedSQL,
)
from src.rewrite.conditions import _CanonicalFragmentPostgres
from src.semantic.snapshot_resolver import (
    SnapshotAuthority,
    resolve_calendar_serving_shape,
)


# Map CalendarTable physical column attributes to the keys the time-variant
# emitter expects in VariantBinding.calendar_columns.
_CALENDAR_COLUMN_ATTRS: tuple[tuple[str, str], ...] = (
    ("date", "date_column"),
    ("year", "year_column"),
    ("half", "half_column"),
    ("quarter", "quarter_column"),
    ("month", "month_column"),
    ("week", "week_column"),
    ("day", "day_column"),
)


def _is_time_dimension(d: object) -> bool:
    """Check whether a resolved dimension represents a time dimension.

    ORM Dimension objects carry ``is_time_dim`` (bool).  Virtual
    dimensions produced by ``_load_hierarchy_level_dimensions`` may
    carry ``dimension_kind``.  Field compatibility uses the same rule.
    """
    return is_time_level(d)


# F-016-04 / F-016-09: the expression-vs-table decision lives in
# shared.semantic.calendar_dialects (single source of truth). Imported lazily
# inside the helper to keep this module's import graph light and to mirror the
# rest of calendar_support's lazy ORM imports.
def _calendar_type_is_expression_capable(calendar_type: str | None) -> bool:
    """True when *calendar_type*'s period boundaries can be computed with
    date arithmetic alone (no physical calendar table required).

    A None / unknown type is treated as expression-capable: None means
    'standard' (Gregorian), and an unknown token would already have been
    rejected at hierarchy-save time. The canonical set covers standard,
    fiscal, iso_week and thai_buddhist; retail_445 and hijri require a bound
    calendar table.
    """
    from shared.semantic.calendar_dialects import (
        EXPRESSION_CAPABLE_CALENDAR_TYPES,
        TABLE_BOUND_CALENDAR_TYPES,
    )

    norm = normalize_calendar_type(calendar_type) or "standard"
    if norm in TABLE_BOUND_CALENDAR_TYPES:
        return False
    # Expression-capable when explicitly listed; anything else (unknown,
    # already-validated) defaults to expression-capable.
    return norm in EXPRESSION_CAPABLE_CALENDAR_TYPES or norm not in TABLE_BOUND_CALENDAR_TYPES


# Bug-10610: name of the placeholder a semi-additive measure renders as inside
# the flat source statement. ``layer_semi_additive`` replaces every occurrence
# before the statement leaves the rewriter; a placeholder that reached a source
# would fail there (fail closed), never return a number.
SEMI_ADDITIVE_PLACEHOLDER = "TESSALLITE_SEMI_ADDITIVE"
_SA_LAYER_ALIAS = "tessallite_sa"
# A row-level value inside a semi-additive placeholder: the period map's
# reference position of the row's period (``period_operations``). The row
# layer joins that map over the persona rows and reads its ``ref<p>``.
PERIOD_REFERENCE_PLACEHOLDER = "TESSALLITE_PERIOD_REF"
_SA_ROWS_ALIAS = "tessallite_sa_rows"
_SA_TIME_RULES = frozenset(
    {"last_non_empty", "first_non_empty", "min", "max", "avg_of_children"}
)


DEFAULT_DATE_SETTING = SETTING_LABEL

# The backing of a measure's default date dimension: ``("column", id)`` or
# ``("uda", id)`` as stored on the deployed measure, or None. One definition,
# shared with the model service.
measure_default_date = default_date_reference


def default_date_on_persona_surface(bound_query: Any, measure: Any) -> bool:
    """Whether the measure's default date binds over the caller's surface.

    True when no persona applies. With a persona, the date must be the backing
    of a dimension the persona gate left on that persona's surface.
    """
    surface = getattr(bound_query, "persona_date_surface", None)
    reference = measure_default_date(measure)
    if surface is None or reference is None:
        return True
    return str(reference[1]) in surface


def missing_default_date_error(measure: Any) -> SemanticBindingError:
    return SemanticBindingError(
        f"Measure {measure.name!r} uses the semi-additive behaviour "
        f"{str(getattr(measure, 'semi_additive_behavior', '')).lower()!r}, which "
        f"needs a date to work from, and the measure has no "
        f"{DEFAULT_DATE_SETTING}. Set the {DEFAULT_DATE_SETTING} on the measure "
        f"and deploy the model."
    )


def unavailable_default_date_error(measure: Any) -> SemanticBindingError:
    """Refusal for a caller whose surface does not hold the measure's date.

    Names the measure and the setting, never the date field itself.
    """
    return SemanticBindingError(
        f"Measure {measure.name!r} uses the semi-additive behaviour "
        f"{str(getattr(measure, 'semi_additive_behavior', '')).lower()!r}, which "
        f"works from the measure's {DEFAULT_DATE_SETTING}. That date is not "
        f"available with your current access, so the measure cannot be "
        f"calculated for you. Ask the model owner for access to it."
    )


def unjoinable_default_date_error(measure: Any) -> SemanticBindingError:
    return SemanticBindingError(
        f"Measure {measure.name!r}: its {DEFAULT_DATE_SETTING} cannot be joined "
        f"to the measure's table in this query. Join the two tables in the "
        f"model, or choose a {DEFAULT_DATE_SETTING} on the measure's own table, "
        f"and deploy the model."
    )


def _unaggregated_measure_occurrences(
    bound_query: Any,
) -> list[tuple[int, Any, str, bool, bool]]:
    """Return unaggregated measure references in each SELECT-item occurrence.

    Aggregate status belongs to each projection occurrence.  A query can
    select both ``closing`` and ``SUM(closing)``; the SUM must not make the
    bare projection safe for a cached route.  Read the existing captured
    SELECT-item text with the same SQLGlot dialect owner used by source
    projection rendering so mixed expressions such as ``flow + SUM(flow)``
    retain the unaggregated reference too.  Tuples contain the item position,
    parsed item, measure name, whether the whole item is a bare column, and
    whether it contains an aggregate.
    """
    logical_query = getattr(bound_query, "logical_query", None)
    select_expressions = getattr(logical_query, "select_expressions", None)
    # A dimension aggregated in the query binds to a query-local measure that
    # represents only that aggregate; another occurrence of the dimension is
    # a dimension, never a bare occurrence of a measure.
    resolved_measures = [
        measure
        for measure in getattr(bound_query, "resolved_measures", None) or []
        if getattr(measure, "is_query_only", False) is not True
    ]
    measure_names = {
        (getattr(measure, "name", None) or "").lower()
        for measure in resolved_measures
        if getattr(measure, "name", None)
    }
    # The binder records the measure each spelling bound to, including a
    # source column name accepted for a renamed measure; an occurrence is
    # reported under that measure's name.
    bound_name_by_spelling = {name: name for name in measure_names}
    resolved_by_id = {
        str(measure.id): measure.name.lower()
        for measure in resolved_measures
        if getattr(measure, "id", None) is not None and getattr(measure, "name", None)
    }
    for inputs in (
        getattr(bound_query, "bare_measure_inputs", None) or {},
        getattr(bound_query, "aggregate_measure_inputs", None) or {},
    ):
        for spelling, bound in inputs.items():
            name = resolved_by_id.get(str(getattr(bound, "id", None)))
            if name is not None:
                bound_name_by_spelling.setdefault(spelling.lower(), name)

    if not select_expressions:
        # A logical query built without SQL SELECT items (test-built or
        # structured inputs): every resolved measure is a bare reference.
        from src.routing.aggregate_matcher import _explicitly_aggregated_measure_names

        explicit = _explicitly_aggregated_measure_names(bound_query)
        return [
            (-1, None, name, False, False)
            for name in measure_names
            if name not in explicit
        ]

    occurrences: list[tuple[int, Any, str, bool, bool]] = []
    for index, item in enumerate(select_expressions):
        raw_text = getattr(item, "raw_text", None)
        if not raw_text:
            name = bound_name_by_spelling.get((getattr(item, "inner_column", None) or "").lower())
            if (
                name is not None
                and not getattr(item, "agg_function", None)
                and not getattr(item, "composable", False)
            ):
                # Structured and test-built logical queries can carry
                # per-item metadata without SQL text.  Honor each item rather
                # than letting another item's aggregate override it.
                occurrences.append(
                    (
                        index,
                        item,
                        name,
                        getattr(item, "classification", None) == "passthrough",
                        False,
                    )
                )
            continue
        try:
            expression = sqlglot.parse_one(raw_text, read="postgres")
        except (sqlglot.errors.ParseError, sqlglot.errors.TokenError):
            # The owning parser admitted this item, but its captured text no
            # longer parses at this consumer boundary.  Preserve any known
            # measure identity and refuse its cached rewrite conservatively.
            name = bound_name_by_spelling.get((getattr(item, "inner_column", None) or "").lower())
            if name is not None:
                has_aggregate = bool(
                    getattr(item, "agg_function", None)
                    or getattr(item, "composable", False)
                )
                occurrences.append((index, item, name, False, has_aggregate))
            continue

        has_aggregate = any(
            isinstance(node, exp.AggFunc) for node in expression.walk()
        )
        base_expression = expression.this if isinstance(expression, exp.Alias) else expression
        while isinstance(base_expression, exp.Paren):
            base_expression = base_expression.this
        is_bare_column = isinstance(base_expression, exp.Column)
        for column in expression.find_all(exp.Column):
            name = bound_name_by_spelling.get((column.name or "").lower())
            if name is None:
                continue
            if not is_aggregate_input(column):
                occurrences.append(
                    (index, item, name, is_bare_column and base_expression is column, has_aggregate)
                )
    return occurrences


def _unaggregated_measure_names(bound_query: Any) -> set[str]:
    return {
        name
        for _, _, name, _, _ in _unaggregated_measure_occurrences(bound_query)
    }


def bare_semi_additive_measure(bound_query: Any) -> str | None:
    """Name of a semi-additive measure the query does not aggregate itself.

    Bug-10610 / Bug-10616: such a measure is served by its period rule over
    per-date totals, which only the source route builds
    (``layer_semi_additive``). A cached artifact holds plain row aggregates
    (aggregate) or fact rows read by the caller's own SQL (pocket), so a
    rewriter onto one refuses when this returns a name and the router serves
    the source route. An explicit ``SUM(closing)`` aggregates the column on
    every route and is not reported.
    """
    unaggregated = _unaggregated_measure_names(bound_query)
    for measure in getattr(bound_query, "resolved_measures", None) or []:
        if (
            is_semi_additive(measure)
            and (measure.name or "").lower() in unaggregated
        ):
            return measure.name
    return None


def _semi_additive_agg(behavior: str, col_expr: str, time_expr: str | None) -> str:
    """Render a semi-additive measure for the flat source statement (PostgreSQL).

    Bug-10610: a semi-additive rule is applied to PER-DATE TOTALS, never to raw
    fact rows. With several accounts (products, stores) on one date the closing
    balance is the sum of every member's balance on the last non-empty date,
    and min / max / average are taken over the date totals. That needs a value
    per (output group, date) before the rule, which one flat aggregate cannot
    express, so the measure is emitted as a placeholder that
    ``layer_semi_additive`` turns into an inner window step over the governed
    relation and an outer aggregate.

    ``time_expr`` is the measure's default date. Every rule needs it: without
    a date there are no per-date totals, and a plain aggregate over the rows
    would be a different number, so none is emitted (Bug-10929). An unknown
    rule keeps the plain SUM.
    """
    b = behavior.lower()
    if b == "by_account":
        # F-015-06: by_account is rejected upstream (source_sql) because it
        # needs per-account dispatch the flat GROUP BY cannot express. Reaching
        # here means the upstream guard was bypassed; fail loud rather than
        # emit a silently-wrong number.
        raise SemanticBindingError(
            "by_account semi-additive behaviour is not supported at query "
            "time (per-account aggregation dispatch is unimplemented)."
        )
    column = sqlglot.parse_one(col_expr, read="postgres")
    if b in _SA_TIME_RULES:
        if time_expr is None:
            raise SemanticBindingError(
                f"Semi-additive {b} needs the measure's {DEFAULT_DATE_SETTING} "
                f"to total each date."
            )
        tree: exp.Expression = exp.Anonymous(
            this=SEMI_ADDITIVE_PLACEHOLDER,
            expressions=[
                exp.Literal.string(b),
                column,
                sqlglot.parse_one(time_expr, read="postgres"),
            ],
        )
    else:
        tree = exp.Sum(this=column)
    # Bug-5173: emit from the expression tree; no SQL fragment is assembled by
    # string formatting.
    return _CanonicalFragmentPostgres().generate(tree)


def _is_sa_placeholder(node: exp.Expression) -> bool:
    return (
        isinstance(node, exp.Anonymous)
        and str(node.name).upper() == SEMI_ADDITIVE_PLACEHOLDER
    )


def layer_semi_additive(
    pg_sql: str,
    period_references: Mapping[str, tuple[str, str, str, list[tuple[str, str]]]] | None = None,
) -> str:
    """Layer the semi-additive placeholders of a flat statement (Bug-10610).

    The flat statement ``SELECT ... FROM <relation> WHERE <filters> GROUP BY g``
    becomes::

        SELECT ... <rule over the per-date totals> ...
        FROM (SELECT <every column the outer query reads>,
                     <per-date window values>
              FROM <relation> WHERE <filters>) AS "tessallite_sa"
        GROUP BY g

    The inner step is the same governed relation (same joins, same WHERE, and
    the per-scan security predicates land inside it), so the rule is derived on
    top of the persona-visible rows. Its windows partition by the outer
    grouping expressions, so every output group gets its own per-date totals:

    * last / first non-empty: the last (first) date on which any member has a
      value, then the SUM of every member's value on that date;
    * min / max / avg_of_children: the per-date SUM, then MIN / MAX / AVG over
      the dates (AVG counts each date once).

    Rows without a date take no part in any rule. A statement without a
    placeholder is returned unchanged. Shapes the layering cannot keep exact
    are refused, never served with a guessed number.

    ``period_references`` resolves the period reference placeholders (a
    running distinct count's restart key): per plan token, the alias, the
    period map statement, its reference column and the pairs (row
    expression, map key column) it is joined on. The persona rows are then
    read first, unchanged, and the map is joined over them, an outer level::

        FROM (SELECT <window values>
              FROM (SELECT <row values> FROM <relation> WHERE <filters>)
                   AS "tessallite_sa_rows"
              LEFT JOIN (<period map>) AS <alias> ON <row keys = map keys>)
             AS "tessallite_sa"
    """
    if SEMI_ADDITIVE_PLACEHOLDER not in pg_sql.upper():
        return pg_sql
    tree = sqlglot.parse_one(pg_sql, read="postgres")
    placeholders = [n for n in tree.find_all(exp.Anonymous) if _is_sa_placeholder(n)]
    if not placeholders:
        return pg_sql
    if not isinstance(tree, exp.Select) or tree.args.get("with_"):
        raise SemanticBindingError(
            "Cannot serve a semi-additive measure in this statement shape."
        )
    group = tree.args.get("group")
    if group is not None and any(
        group.args.get(key) for key in ("grouping_sets", "cube", "rollup")
    ):
        # The XMLA gateway answers this typed refusal with one query per grain,
        # each of which is layered exactly.
        raise UnsupportedSQL(
            "A rollup lattice cannot carry a semi-additive measure: each "
            "grouping set needs its own per-date totals."
        )
    from_ = tree.args.get("from_")
    joins = list(tree.args.get("joins") or [])
    if from_ is None:
        raise SemanticBindingError(
            "Cannot serve a semi-additive measure without a source relation."
        )
    sources = {
        node.this.alias_or_name for node in [from_, *joins] if node.this is not None
    }
    outer_keys = ("expressions", "group", "having", "order")
    outer_nodes = [
        node
        for key in outer_keys
        for node in (
            tree.args.get(key) if isinstance(tree.args.get(key), list)
            else [tree.args.get(key)]
        )
        if node is not None
    ]
    for node in outer_nodes:
        # COUNT(*) reads the unchanged inner row population; its Star is an
        # aggregate argument, not an output wildcard.
        projection_star = any(
            not (isinstance(star.parent, exp.Count) and star.parent.this is star)
            for star in node.find_all(exp.Star)
        )
        if node.find(exp.Select) or projection_star:
            raise SemanticBindingError(
                "Cannot serve a semi-additive measure beside a nested query "
                "or a star projection."
            )
    if any(
        ph.find_ancestor(exp.Where, exp.Join, exp.From) is not None
        for ph in placeholders
    ):
        raise SemanticBindingError(
            "A semi-additive measure cannot be used as a row-level value."
        )
    partition = [g.copy() for g in (group.expressions if group else [])]
    if any(isinstance(g, exp.Literal) for g in partition):
        raise SemanticBindingError(
            "Cannot serve a semi-additive measure with a positional GROUP BY."
        )

    def _inner(name: str) -> exp.Column:
        return exp.column(name, table=_SA_LAYER_ALIAS, quoted=True)

    inner_items: list[exp.Expression] = []
    inner_name_by_sql: dict[str, str] = {}

    def _project(expr: exp.Expression, prefix: str) -> exp.Column:
        """Project *expr* once from the inner step; return its outer column."""
        key = expr.sql(dialect="postgres")
        name = inner_name_by_sql.get(key)
        if name is None:
            name = f"{prefix}{len(inner_items)}"
            inner_name_by_sql[key] = name
            inner_items.append(exp.alias_(expr.copy(), name, quoted=True))
        return _inner(name)

    def _window(func: exp.Expression, parts: list[exp.Expression],
                order: exp.Expression | None = None) -> exp.Window:
        return exp.Window(
            this=func,
            partition_by=[p.copy() for p in parts] or None,
            order=exp.Order(expressions=[exp.Ordered(this=order.copy())])
            if order is not None else None,
        )

    for ph in placeholders:
        rule = ph.expressions[0].name
        value, time = ph.expressions[1].copy(), ph.expressions[2].copy()
        dated_value = exp.Case(
            ifs=[exp.If(this=exp.Not(this=exp.Is(this=time.copy(), expression=exp.Null())),
                        true=value.copy())],
        )
        if rule == "count_distinct_period":
            if len(ph.expressions)<4:
                raise SemanticBindingError("Cannot resolve complete period distinct membership")
            # Dated and undated rows are partitioned apart by a scalar flag:
            # SQL Server refuses a predicate in PARTITION BY (Bug-11695).
            undated = exp.Case(
                ifs=[exp.If(this=exp.Is(this=time.copy(), expression=exp.Null()),
                            true=exp.Literal.number(1))],
                default=exp.Literal.number(0),
            )
            membership_parts = [part.copy() for part in ph.expressions[3:]]+[
                value.copy(),undated,
            ]
            first_row = _project(_window(exp.RowNumber(),membership_parts,order=time),"tessallite_sa_w")
            v_col = _project(value,"tessallite_sa_c")
            t_col = _project(time,"tessallite_sa_c")
            admitted = exp.and_(
                exp.EQ(this=first_row,expression=exp.Literal.number(1)),
                exp.Not(this=exp.Is(this=v_col,expression=exp.Null())),
                exp.Not(this=exp.Is(this=t_col,expression=exp.Null())),
            )
            outer = exp.Sum(this=exp.Case(ifs=[exp.If(this=admitted,true=exp.Literal.number(1))],default=exp.Literal.number(0)))
        elif rule in ("last_non_empty", "first_non_empty"):
            agg = exp.Max if rule == "last_non_empty" else exp.Min
            valued_date = exp.Case(
                ifs=[exp.If(this=exp.Not(this=exp.Is(this=value.copy(), expression=exp.Null())),
                            true=time.copy())],
            )
            pick = _project(_window(agg(this=valued_date), partition), "tessallite_sa_w")
            v_col = _project(value, "tessallite_sa_c")
            t_col = _project(time, "tessallite_sa_c")
            outer: exp.Expression = exp.Sum(this=exp.Case(
                ifs=[exp.If(this=exp.EQ(this=t_col, expression=pick), true=v_col.copy())],
            ))
        else:
            per_date = [*partition] + (
                [] if any(p == time for p in partition) else [time]
            )
            total = _project(
                _window(exp.Sum(this=dated_value), per_date), "tessallite_sa_w",
            )
            if rule == "min":
                outer = exp.Min(this=total)
            elif rule == "max":
                outer = exp.Max(this=total)
            else:
                first_row = _project(
                    _window(exp.RowNumber(), per_date, order=time),
                    "tessallite_sa_w",
                )
                outer = exp.Avg(this=exp.Case(
                    ifs=[exp.If(this=exp.EQ(this=first_row, expression=exp.Literal.number(1)),
                                true=total.copy())],
                ))
        ph.replace(outer)

    output_names = {
        e.alias_or_name for e in tree.expressions if isinstance(e, exp.Alias)
    }

    def _move(node: exp.Expression) -> exp.Expression:
        if not isinstance(node, exp.Column):
            return node
        if node.table == _SA_LAYER_ALIAS:
            return node
        if not node.table:
            if node.name in output_names:
                return node
            raise SemanticBindingError(
                f"Cannot serve a semi-additive measure: unqualified column "
                f"{node.name!r} in the outer query."
            )
        if node.table not in sources:
            raise SemanticBindingError(
                f"Cannot serve a semi-additive measure: column {node.sql()!r} "
                f"does not belong to the query relation."
            )
        return _project(node, "tessallite_sa_c")

    for key in outer_keys:
        value = tree.args.get(key)
        if value is None:
            continue
        if isinstance(value, list):
            tree.set(key, [v.transform(_move) for v in value])
        else:
            tree.set(key, value.transform(_move))

    inner = exp.Select(expressions=inner_items)
    inner.set("from_", from_)
    if joins:
        inner.set("joins", joins)
    where = tree.args.get("where")
    if where is not None:
        inner.set("where", where)
    inner = _join_period_references(inner, period_references or {})
    tree.set("joins", None)
    tree.set("where", None)
    tree.set("from_", exp.From(this=exp.Subquery(
        this=inner, alias=exp.TableAlias(this=exp.to_identifier(_SA_LAYER_ALIAS, quoted=True)),
    )))
    return tree.sql(dialect="postgres")


def _map_column(alias: str, column: str) -> exp.Column:
    """``"<alias>".<column>``: a period map column; its names are plain (``k1``, ``ref0``)."""
    return exp.Column(this=exp.Identifier(this=column, quoted=False),
                      table=identifier_node(alias, strip_existing=False))


def _join_period_references(
    rows: exp.Select,
    period_references: Mapping[str, tuple[str, str, str, list[tuple[str, str]]]],
) -> exp.Select:
    """The row step ``rows`` with its period reference placeholders resolved.

    Without a placeholder ``rows`` is returned as it is. Otherwise every
    column of the query relation that ``rows`` reads, and every row key of a
    map, is projected from ``rows`` unchanged (same relation, same filters,
    the per-scan security predicates inside it); each map is joined once over
    that projection, and the placeholder becomes the map's reference column.
    The map is joined by plain equality, which a source can hash: a row with
    an empty period key gets no position, as the map gives none to a member
    with an empty key (``period_map.cell_position_sql``).
    """
    references = [
        node for node in rows.find_all(exp.Anonymous)
        if str(node.name).upper() == PERIOD_REFERENCE_PLACEHOLDER
    ]
    if not references:
        return rows
    projected: list[exp.Expression] = []
    names: dict[str, str] = {}

    def _row(expr: exp.Expression) -> exp.Column:
        key = expr.sql(dialect="postgres")
        if key not in names:
            names[key] = f"tessallite_sa_r{len(projected)}"
            projected.append(exp.alias_(expr.copy(), names[key], quoted=True))
        return exp.column(names[key], table=_SA_ROWS_ALIAS, quoted=True)

    joined: dict[str, exp.Join] = {}
    for node in references:
        token = node.expressions[0].name if node.expressions else None
        if token not in period_references:
            raise SemanticBindingError(
                "Cannot resolve the period a running distinct count restarts at."
            )
        alias, map_sql, column, keys = period_references[token]
        if alias not in joined:
            # LEFT JOIN (<map>) AS "<alias>" ON <row key> = "<alias>".<map key> AND ...
            on = [
                exp.EQ(this=_row(sqlglot.parse_one(expression, read="postgres")),
                       expression=_map_column(alias, key))
                for expression, key in keys
            ]
            joined[alias] = exp.Join(
                this=exp.Subquery(
                    this=sqlglot.parse_one(map_sql, read="postgres"),
                    alias=exp.TableAlias(this=identifier_node(alias, strip_existing=False)),
                ),
                side="LEFT", on=exp.and_(*on) if on else None,
            )
        node.replace(_map_column(alias, column))

    if any(item.find(exp.Select) for item in rows.expressions):
        raise SemanticBindingError(
            "Cannot serve a semi-additive measure beside a nested query."
        )
    maps = set(joined)

    def _lift(node: exp.Expression) -> exp.Expression:
        # Every column except a map's is read from the relation, however it
        # is qualified (a struct field has a part above its table).
        if isinstance(node, exp.Column) and node.table not in maps:
            return _row(node)
        return node

    items = [item.transform(_lift) for item in rows.expressions]
    step = exp.Select(expressions=projected)
    for key in ("from_", "joins", "where"):
        if rows.args.get(key) is not None:
            step.set(key, rows.args[key])
    outer = exp.Select(expressions=items)
    outer.set("from_", exp.From(this=exp.Subquery(
        this=step, alias=exp.TableAlias(this=exp.to_identifier(_SA_ROWS_ALIAS, quoted=True)),
    )))
    outer.set("joins", list(joined.values()))
    return outer


def _model_id_of(objs: list[Any]) -> Any | None:
    """First non-null ``model_id`` across *objs* (measures share one model)."""
    for o in objs:
        mid = getattr(o, "model_id", None)
        if mid is not None:
            return mid
    return None


def _hydrate_calendar_from_snapshot(row: dict[str, Any]) -> Any:
    """Build a transient (un-persisted) ``CalendarTable`` from a snapshot row.

    Only keys that map to real ORM columns are passed, each typed by its
    declared column (``coerce_snapshot_column``), never by the string's shape;
    a value that does not fit raises ``SnapshotValueError`` (Bug-13111). The
    result exposes the same attributes the rewriter reads from a live row
    (``calendar_type``, ``fiscal_year_start_month``, ``table_name``,
    ``date_column`` and the period column map), so no downstream consumer can tell
    a pinned calendar from a live one.
    """
    from shared.db.models import CalendarTable

    columns = CalendarTable.__table__.columns
    kwargs = {
        k: coerce_snapshot_column(v, columns[k]) for k, v in row.items() if k in columns
    }
    return CalendarTable(**kwargs)


async def _published_calendar_shape(model_id: Any, db: Any) -> Any:
    authority, shape = await resolve_calendar_serving_shape(model_id, db)
    if authority is SnapshotAuthority.UNDEPLOYED:
        raise ModelNotDeployedError(
            "Deploy the model before querying its calendar periods."
        )
    if authority is not SnapshotAuthority.DEPLOYED or shape is None:
        raise DeployedSnapshotUnavailableError(
            "The deployed model snapshot is unavailable; redeploy the model "
            "before querying its calendar periods."
        )
    return shape


async def _resolve_calendar_binding(
    db: Any, period_aware_measures: list[Any], *, deployed_shape: Any = None,
) -> Any | None:
    """Read the direct and legacy calendar pins from one deployed model."""
    resolved_cal_ids = {
        str(measure.resolved_calendar_id) for measure in period_aware_measures
        if getattr(measure, "resolved_calendar_id", None) is not None
    }
    legacy_alias_ids = {
        str(measure.calendar_model_table_id) for measure in period_aware_measures
        if getattr(measure, "calendar_model_table_id", None) is not None
    }
    if not resolved_cal_ids and not legacy_alias_ids:
        return None

    shape = deployed_shape if deployed_shape is not None else await _published_calendar_shape(
        _model_id_of(period_aware_measures), db,
    )
    for alias_id in legacy_alias_ids:
        alias = shape.tables_by_id.get(alias_id)
        calendar_id = alias.get("calendar_table_id") if alias is not None else None
        if calendar_id is not None:
            resolved_cal_ids.add(str(calendar_id))
    if not resolved_cal_ids:
        return None
    if len(resolved_cal_ids) > 1:
        raise SemanticBindingError(
            "Period-aware measures in this query reference more than one "
            "calendar; split the query so each pivot uses a single calendar."
        )

    row = shape.calendar_tables_by_id.get(next(iter(resolved_cal_ids)))
    if row is None:
        raise SemanticBindingError(
            "The deployed model snapshot does not contain the calendar bound "
            "to this query's period-aware measures; redeploy the model after "
            "binding the calendar."
        )
    return _hydrate_calendar_from_snapshot(row)


def _build_calendar_columns(calendar: Any) -> dict[str, str]:
    """Convert a CalendarTable row to the calendar_columns dict expected
    by the time-variant emitter. Skips attributes that are NULL."""
    return {
        key: value
        for key, attr in _CALENDAR_COLUMN_ATTRS
        if (value := getattr(calendar, attr, None))
    }


async def _resolve_hierarchy_calendar_rules(
    db: Any, time_dim: Any, model_id: Any, *, deployed_shape: Any = None,
) -> tuple[str, int | None]:
    """Read the hierarchy calendar from the deployed model."""
    shape = deployed_shape if deployed_shape is not None else await _published_calendar_shape(model_id, db)
    return _hierarchy_calendar_rules_from_snapshot(shape, time_dim)


def _hierarchy_calendar_rules_from_snapshot(
    shape: Any, time_dim: Any,
) -> tuple[str, int | None]:
    """Find the calendar by hierarchy id or by the declared level key."""
    rows = shape.hierarchy_rows or []

    # Path 1: match the hierarchy the dimension belongs to by id.
    hierarchy_id = getattr(time_dim, "hierarchy_id", None)
    if hierarchy_id is not None:
        hid = str(hierarchy_id)
        for h in rows:
            if str(h.get("id")) == hid:
                return (
                    normalize_calendar_type(h.get("calendar_type")) or "standard",
                    h.get("fiscal_year_start_month"),
                )
        # Names a hierarchy absent from the snapshot; fall through to column match.

    # Explicit UDA dimensions use the canonical pinned level owner. A name or
    # time role alone cannot choose a calendar (Bug-10816).
    uda_id = getattr(time_dim, "user_defined_attribute_id", None)
    if uda_id is not None:
        from src.semantic.snapshot_resolver import hierarchy_level_dimensions_from_snapshot
        hierarchy_ids = {
            str(level.hierarchy_id) for level in hierarchy_level_dimensions_from_snapshot(shape)
            if level.is_time_dim and level.user_defined_attribute_id is not None
            and str(level.user_defined_attribute_id) == str(uda_id)
        }
        for h in rows:
            if str(h.get("id")) in hierarchy_ids:
                return (normalize_calendar_type(h.get("calendar_type")) or "standard",
                        h.get("fiscal_year_start_month"))

    # Plain date dimension — match a time hierarchy's physical-column level.
    src_col_id = getattr(time_dim, "source_column_id", None)
    if src_col_id is None:
        return ("standard", None)
    scid = str(src_col_id)
    for h in rows:
        if h.get("dimension_kind") != "time":
            continue
        for lvl in h.get("levels", []) or []:
            if (
                lvl.get("key_attribute_source") == "physical_column"
                and str(lvl.get("key_attribute_id")) == scid
            ):
                return (
                    normalize_calendar_type(h.get("calendar_type")) or "standard",
                    h.get("fiscal_year_start_month"),
                )
    return ("standard", None)
