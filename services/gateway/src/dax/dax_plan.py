"""The gateway's one DAX translator: governed statements and the answer (Bug-10554).

``plan_dax_batch`` reads each query of a DAX request (``dax_ast``) into an answer shape
(``dax_shapes``); ``DaxQuery.answer`` asks the query router one plain SQL
statement per grain and filter context (the caller's ``execute`` is the
governed call, with the caller's persona) and assembles the rows as Analysis
Services does: subtotal rows and flags, rows whose measures are all blank
removed, measures written in the query computed from governed values, TOPN
with ties, ORDER BY and START AT.
Specification: ``docs/architecture/architecture_dax-translation.md``.
"""
from __future__ import annotations

import asyncio
import itertools
import logging
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Awaitable, Callable

from sqlglot import exp, parse_one

from shared.connector_qualify import quote_literal, render_node
from shared.schemas.measure_kinds import is_time_variant
from shared.semantic.named_set_binding import build_binding_probe_sql
from shared.sqlglot_postgres_functions import postgres_binary_literal

from .dax_ast import Node, parse_queries
from .dax_execution import DaxExecution
from .dax_filters import Filter, Names, qi
from .dax_measure_functions import ROW_CONTEXT
from .dax_measures import _AGGREGATIONS, Base, DaxDate, binary
from .dax_shapes import Output, Shape, Shapes, literal_value
from .dax_rows import sorted_rows, start_at, top_rows
from .dax_tables import TablePlanner
from .subtotal_engine import SEMI_ADDITIVE_AGG, gateway_measure_agg
from .tabular_model import CONFIG, binary_bytes, build_tabular_model
from .xmla_types import ExactIntegerMember

logger = logging.getLogger(__name__)

Execute = Callable[[str], Awaitable[list[dict[str, Any]]]]
TextOrder = Callable[[str, list[str]], Awaitable[bool]]
Row = dict[str, Any]
_MAX_FILTER_VALUES: int = int(CONFIG["dax"]["max_filter_values"])


@dataclass
class Statement:
    grain: tuple[str, ...]
    where: tuple[str, ...]
    bases: list[Base] = field(default_factory=list)
    order_limit: str = ""
    limit: int | None = None

    def alias(self, base: Base) -> str:
        return f"__b{self.bases.index(base)}"


def plan_dax_batch(
    statement: str,
    *,
    table_name: str,
    measures_meta: list[dict[str, Any]],
    dimensions_meta: list[dict[str, Any]],
    hierarchy_meta: list[dict[str, Any]] | None,
    model_slug: str,
    text_order: TextOrder | None = None,
) -> list["DaxQuery"]:
    """Plan each ``EVALUATE`` of a DAX request, in order, or ``ValueError``
    with the reason it is refused. A refusal of one refuses the request.
    ``text_order`` is the router's verdict on the source's text order
    (``DaxExecution``); without it no TOPN on text is cut by the source."""
    try:
        return _plan(statement, table_name, measures_meta, dimensions_meta, hierarchy_meta, model_slug,
                     text_order)
    except RecursionError:
        raise ValueError(_TOO_DEEP) from None


def plan_dax(statement: str, **model: Any) -> "DaxQuery":
    """Plan a DAX request with one ``EVALUATE``."""
    (query,) = plan_dax_batch(statement, **model)
    return query


# A statement nested beyond the interpreter's recursion limit is refused with a
# reason, not a server error (review A-10).
_TOO_DEEP = "This DAX statement is nested too deeply to be answered; simplify the expression."


def plan_dax_bindings(
    statement: str, *, table_name: str, measures_meta: list[dict[str, Any]],
    dimensions_meta: list[dict[str, Any]], hierarchy_meta: list[dict[str, Any]],
    model_slug: str,
) -> list[str]:
    """Render every governed leaf, including lazy table dependencies."""
    try:
        return _plan(
            statement, table_name, measures_meta, dimensions_meta, hierarchy_meta, model_slug,
            bind_only=True,
        )
    except RecursionError:
        raise ValueError(_TOO_DEEP) from None


def _plan(statement, table_name, measures_meta, dimensions_meta, hierarchy_meta, model_slug,
          text_order=None, *, bind_only=False):
    model = build_tabular_model(table_name, measures_meta, dimensions_meta, hierarchy_meta or [])
    resolver = _BindingNames if bind_only else Names
    names = resolver(
        measures_meta, dimensions_meta, hierarchy_meta, table_name,
        hierarchy_aliases={h.name: h.source_name for h in model.hierarchies if h.name != h.source_name},
        column_aliases={c.alias: c.name for c in model.columns if c.alias},
    )
    queries = parse_queries(statement, reject_duplicate_definitions=bind_only)
    if not queries:
        raise ValueError("A DAX query needs an EVALUATE.")
    for table in queries[0].measure_tables.values():
        names.table(table, allow_hierarchy=False)
    execution = DaxExecution(text_order)

    def answer(shape, execute):
        return DaxQuery(shape, names, model_slug, [], [], model, execution).answer(execute)

    # One table planner per request: the EVALUATEs of a batch share its
    # variables, so a variable's governed table is answered once.
    tables = TablePlanner(Shapes(queries[0], names, model), answer, execution)
    planned = [_plan_one(query, names, model, model_slug, tables, execution) for query in queries]
    count = 0
    governed = [query for query in planned if isinstance(query, DaxQuery)]
    if bind_only:
        governed.extend(
            DaxQuery(shape, names, model_slug, [], [], model, execution)
            for shape in _binding_declaration_shapes(tables)
        )
    # Includes scalar/table dependencies and all possible lazy branches.
    # Shared variables create one governed leaf, matching Table.rows memoization.
    governed.extend(DaxQuery(shape, names, model_slug, [], [], model, execution) for shape in tables.governed_shapes)
    for query in governed:
        count += query.statement_count()
        execution.admit(count)
    if bind_only:
        probes = [sql for query in governed for sql in query.binding_statements()]
        probes.extend(names.omitted_field_probes(probes, model_slug))
        probes = list(dict.fromkeys(probes))
        execution.admit(len(probes))
        return probes
    return planned


def _binding_declaration_shapes(tables: TablePlanner):
    """Plan declaration bodies because the library also displays unused ones."""
    from .dax_shapes import Pending

    for name in tables.query.vars:
        try:
            tables.variable(name)
        except ValueError:
            # A DEFINE VAR used as a filter can be valid only in that role.
            filters = tables.shapes.filter_table(Node("ident", name=name, text=name))
            if isinstance(filters, Pending):
                yield filters.shape
    for name, expression in tables.query.measures.items():
        shape = Shape(single_row=True)
        tables.shapes._measure(shape, name, expression)
        yield shape


class _BindingNames(Names):
    """Keep the model references used to plan, even for context-only terms."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.binding_columns: set[str] = set()
        self.binding_measures: dict[str, dict[str, Any]] = {}

    def column(self, node: Node) -> str:
        column = super().column(node)
        self.binding_columns.add(column)
        return column

    def measure(self, name: str) -> dict[str, Any] | None:
        measure = super().measure(name)
        if measure is not None:
            self.binding_measures[measure["name"]] = measure
        return measure

    def omitted_field_probes(self, statements: list[str], relation: str) -> list[str]:
        referenced = {
            column.name for sql in statements
            for column in parse_one(sql, read="postgres").find_all(exp.Column)
        }
        probes = [
            build_binding_probe_sql(model_relation=relation, dimension_columns=[column], measure_aggregates=[])
            for column in sorted(self.binding_columns - referenced)
        ]
        for name in sorted(self.binding_measures.keys() - referenced):
            agg = gateway_measure_agg(self.binding_measures[name])
            probes.append(build_binding_probe_sql(
                model_relation=relation, dimension_columns=[],
                measure_aggregates=[qi(name) if agg == SEMI_ADDITIVE_AGG else f"{agg}({qi(name)})"],
            ))
        return probes


def _plan_one(query, names, model, model_slug, tables: TablePlanner, execution):
    """A governed shape where the shape planner reads the expression;
    otherwise table functions over the answered rows (``dax_tables``)."""
    shapes = Shapes(query, names, model)
    start = [literal_value(v) for v in query.start_at]
    try:
        shape = shapes.build(query.table)
    except ValueError as refused:
        if not tables.composes(query.table):
            raise
        try:
            return tables.plan(query, start)
        except ValueError as also:
            if str(also) == str(refused):
                raise
            raise ValueError(f"{refused} {also}") from None
    order = [(shapes._key(shape, key), descending) for key, descending in query.order_by]
    if any(o.hidden for o, _d in order):
        raise ValueError("DAX ORDER BY names a column that is not in the answer.")
    if len(start) > len(order):
        raise ValueError("START AT has more values than ORDER BY has keys.")
    return DaxQuery(shape, names, model_slug, order, start, model, execution)


class DaxQuery:
    def __init__(self, shape: Shape, names: Names, model_slug: str, order, start, model, execution=None) -> None:
        self.shape, self.names, self.model_slug = shape, names, model_slug
        self.order, self.start = order, start
        self.execution = execution or DaxExecution()
        # Declared tabular types: the router sends NUMERIC as decimal text.
        self._column_types = {c.name: c.type for c in model.columns}
        self._exact_numeric_members = {c.name for c in model.columns if c.exact_numeric_member}

    def columns(self) -> list[tuple[str, str]]:
        """``(sql:field, tabular type)`` of the answer's columns."""
        return [(o.field, o.type) for o in self.shape.visible()]

    async def answer(self, execute: Execute) -> list[Row]:
        try:
            return await self._answer(self.execution.bind(execute))
        except RecursionError:
            raise ValueError(_TOO_DEEP) from None

    async def _answer(self, execute: Execute) -> list[Row]:
        rows = await self._rows(self.shape, execute)
        if self.order:
            if self.start:
                rows = start_at(rows, self.order, self.start)
            rows = sorted_rows(rows, self.order)
        fields = [o.field for o in self.shape.visible()]
        return [{f: row.get(f) for f in fields} for row in rows]

    # -- one shape --------------------------------------------------------
    def _statement_plans(self, shape: Shape, filters: list[Filter]):
        statements: dict[tuple, Statement] = {}
        grains = _grains(shape, self.execution.max_statements + 1)
        plans = []
        group_row_filters = shape.group_row_filters
        for kept, flags in grains:
            row_key = self._statement(statements, kept, filters, group_row_filters, None)
            plans.append((kept, flags, row_key))
            for out in shape.outputs:
                if out.measure is not None:
                    for base in out.measure.bases:
                        self._statement(statements, kept, filters, group_row_filters, base)
            for measure in shape.row_filters:
                for base in measure.bases:
                    self._statement(statements, kept, filters, group_row_filters, base)
        return statements, grains, plans

    def statement_count(self, shape: Shape | None = None) -> int:
        shape = shape or self.shape
        filters = list(shape.filters)
        count = 0
        for index, pending in enumerate(shape.pending):
            count += self.statement_count(pending.shape)
            columns = frozenset(o.column for o in pending.shape.outputs if o.kind == "group")
            filters.append(Filter(columns, f"<pending filter {index}>"))
        statements, _grains, _plans = self._statement_plans(shape, filters)
        return count + sum(bool(st.grain or st.bases) for st in statements.values())

    def binding_statements(self, shape: Shape | None = None) -> list[str]:
        shape = shape or self.shape
        filters = list(shape.filters)
        probes = []
        for pending in shape.pending:
            probes.extend(self.binding_statements(pending.shape))
            columns = frozenset(o.column for o in pending.shape.outputs if o.kind == "group")
            # Binding needs the same filter columns. The member values are
            # data, and they are only materialized during ordinary execution.
            predicate = " AND ".join(f"{qi(column)} IS NULL" for column in sorted(columns))
            filters.append(Filter(columns, predicate or "1 = 0"))
        statements, _grains, _plans = self._statement_plans(shape, filters)
        probes.extend(self._sql(st) for st in statements.values() if st.grain or st.bases)
        return probes

    async def _rows(self, shape: Shape, execute: Execute, source_row_cap: int | None = None) -> list[Row]:
        filters = list(shape.filters)
        for pending in shape.pending:
            filters.append(await self._materialise(pending.shape, execute))
        statements, grains, plans = self._statement_plans(shape, filters)
        pushed = await self._push_topn(shape, statements, grains)
        sql = {key: self._sql(st, source_row_cap) for key, st in statements.items() if st.grain or st.bases}
        logger.info("[XMLA-DAX] %d governed statement(s): %r", len(sql), [s[:300] for s in sql.values()])
        results = dict(zip(sql, await asyncio.gather(*(execute(s) for s in sql.values()))))
        if source_row_cap is not None and any(len(rows) > source_row_cap for rows in results.values()):
            raise ValueError(f"A DAX filter input exceeds its cap; at most {source_row_cap} values are allowed. Narrow the filter.")
        results = {key: [self._typed(statements[key], r) for r in rows] for key, rows in results.items()}
        indexed = {key: {tuple(r.get(c) for c in statements[key].grain): r for r in rows}
                   for key, rows in results.items()}

        answer: list[Row] = []
        memo: dict = {}  # member listings and rankings, worked out once per answer
        for kept, flags, row_key in plans:
            keys = [()] if shape.single_row or row_key not in results else [
                tuple(r.get(c) for c in statements[row_key].grain) for r in results[row_key]
            ]
            for key in keys:
                values = dict(zip(kept, key))
                get = _Getter(self, statements, results, indexed, kept, filters,
                              shape.group_row_filters, values, memo)
                row = self._row(shape, get, flags, values)
                if row is not None:
                    answer.append(row)
        if shape.topn and not pushed:
            count, keys = shape.topn
            answer = top_rows(answer, keys, count)
        return answer

    def _row(self, shape, get: "_Getter", flags, values) -> Row | None:
        row: Row = {}
        for out in shape.outputs:
            if out.kind == "group":
                row[out.field] = values.get(out.column)
            elif out.kind == "flag":
                row[out.field] = flags[out.column]
            else:
                row[out.field] = out.measure.compute(get)
        measures = _blank_test_measures(shape)
        if shape.remove_blank and measures and all(row[o.field] is None for o in measures):
            return None
        if any(not binary("&&", m.compute(get), True) for m in shape.row_filters):
            return None
        return row

    async def _materialise(self, shape: Shape, execute: Execute) -> Filter:
        """A value or top-N filter table: its rows' group values as a filter."""
        rows = await self._rows(shape, execute, source_row_cap=_MAX_FILTER_VALUES)
        groups = [o for o in shape.outputs if o.kind == "group"]
        if len(rows) > _MAX_FILTER_VALUES:
            raise ValueError(
                f"A DAX filter table selects {len(rows)} values; this server filters by "
                f"at most {_MAX_FILTER_VALUES}. Narrow the filter."
            )
        tuples = sorted({tuple(row[o.field] for o in groups) for row in rows}, key=repr)
        columns = [o.column for o in groups]
        if not tuples:
            return Filter(frozenset(columns), "1 = 0")
        tests = []
        for values in tuples:
            parts = [f"{qi(c)} IS NULL" if v is None else f"{qi(c)} = {_literal(v)}"
                     for c, v in zip(columns, values)]
            tests.append("(" + " AND ".join(parts) + ")")
        return Filter(frozenset(columns), "(" + " OR ".join(tests) + ")")

    def _typed(self, st: Statement, row: Row) -> Row:
        """Decode the router's decimal and binary text by declared tabular type."""
        out = dict(row)
        for column in st.grain:
            out[column] = self._typed_member(out.get(column), column)
        for base in st.bases:
            alias = st.alias(base)
            if base.measure_result_type is not None:
                kind = base.measure_result_type
            elif base.aggregation in {"MEMBERS", "MIN", "MAX"} and base.expression is None:
                out[alias] = self._typed_member(out.get(alias), base.measure)
                continue
            elif base.aggregation in ("COUNT", "COUNT_DISTINCT", "NULLS"):
                kind = "int64"
            elif base.expression is not None:
                kind = "double"
            else:
                kind = self._column_types.get(base.measure)
            out[alias] = _typed_value(out.get(alias), kind)
        return out

    def _typed_member(self, value, column: str):
        if column in self._exact_numeric_members:
            return _exact_member(value)
        kind = self._column_types.get(column)
        value = _typed_value(value, kind)
        if kind == "int64" and type(value) is int:
            # UNION output metadata belongs to its first operand. Keep the
            # dimension key identifiable even after subsequent table operations.
            return ExactIntegerMember(value)
        return value

    # -- statements -------------------------------------------------------
    def _key(self, kept, filters, group_row_filters, base: Base | None) -> tuple:
        if base is None:
            return (tuple(kept), tuple(sorted({f.sql for f in (*filters, *group_row_filters)})))
        ctx = base.context
        if ctx.remove_all:
            grain, where = (), []
        else:
            # ALLSELECTED: the row's grouping goes, the query's filters stay.
            grain = tuple(c for c in kept if c not in _ungrouped(ctx, kept))
            for f in filters:
                if f.columns & ctx.removed and not f.columns <= ctx.removed:
                    raise ValueError(
                        "A DAX filter over several columns is only partly removed by "
                        "ALL/REMOVEFILTERS or CALCULATE; this server does not split it."
                    )
            where = [f.sql for f in filters if not f.columns & ctx.removed]
            if group_row_filters:
                # Only retained visual keys can drop whole groups. A VALUES
                # iterator keeps its own visual key, while peer iterators
                # release it and add it back below only as a member key.
                group_columns = set(grain)
                meta = self.names.measure(base.measure) or {}
                if is_time_variant(meta):
                    group_columns -= self.names.period_dependencies(meta)
                where.extend(f.sql for f in group_row_filters if f.columns <= group_columns)
        where += [f.sql for f in ctx.conditions]
        # An iterator's or RANKX's column: one value per member (Bug-12845).
        grain += tuple(c for c in ctx.grouped if c not in grain)
        return (grain, tuple(sorted(set(where))))

    def _statement(self, statements, kept, filters, group_row_filters, base: Base | None) -> tuple | None:
        if base is not None and base.aggregation in ROW_CONTEXT:
            return None  # answered from the row's own context
        key = self._key(kept, filters, group_row_filters, base)
        st = statements.setdefault(key, Statement(key[0], key[1]))
        if base is not None and base not in st.bases:
            st.bases.append(base)
        return key

    def _aggregate(self, base: Base) -> str:
        meta = self.names.measure(base.measure) or {}
        agg = base.aggregation or gateway_measure_agg(meta)
        if base.expression is not None:
            return f"{agg}({base.expression})"
        column = qi(base.measure)
        if agg == "NULLS":  # blank cells of a column (Bug-12845)
            return f"(COUNT(*) - COUNT({column}))"
        if agg == "MEMBERS":  # a column in the grain: its members
            return f"MIN({column})"
        if agg == "COUNT_DISTINCT":
            return f"COUNT(DISTINCT {column})"
        if agg == SEMI_ADDITIVE_AGG:
            return column
        return f"{agg}({column})"

    def _sql(self, st: Statement, source_row_cap: int | None = None) -> str:
        select = [qi(c) for c in st.grain] + [f"{self._aggregate(b)} AS {qi(st.alias(b))}" for b in st.bases]
        sql = f"SELECT {', '.join(select)} FROM {qi(self.model_slug)}"
        if st.where:
            sql += " WHERE " + " AND ".join(st.where)
        if st.grain:
            sql += " GROUP BY " + ", ".join(qi(c) for c in st.grain)
        elif any(self._aggregate(b) == qi(b.measure) for b in st.bases):
            sql += " GROUP BY ()"  # a bare semi-additive measure's grand total
        limits = [limit for limit in (st.limit, source_row_cap + 1 if source_row_cap is not None else None)
                  if limit is not None]
        return sql + st.order_limit + (f" LIMIT {min(limits)}" if limits else "")

    async def _push_topn(self, shape: Shape, statements, grains) -> bool:
        """TOPN over one statement whose order keys hold every group column is
        answered by the source (ORDER BY ... LIMIT n): no row can tie.

        Text keys are cut there only when the router reports that the source's
        measured behaviour profile orders and groups them as this answer does,
        ignoring letter case (constitution 4.17, owner answer 12, Bug-13175).
        Otherwise the source's collation could choose other rows than the
        gateway's order, so the gateway cuts the answer itself."""
        if not shape.topn or len(grains) != 1 or len(statements) != 1 or shape.row_filters or shape.pending:
            return False
        count, keys = shape.topn
        (st,) = statements.values()
        groups = {o.column for o in shape.outputs if o.kind == "group"}
        if not groups <= {o.column for o, _d in keys if o.kind == "group"}:
            return False
        parts = []
        for out, descending in keys:
            if out.type == "binary":
                return False
            if out.kind == "group":
                expr = qi(out.column)
            elif out.measure is not None and out.measure.model_measure is not None and len(out.measure.bases) == 1:
                expr = self._aggregate(next(iter(out.measure.bases)))
            else:
                return False
            parts.append(f"{expr} {'DESC NULLS LAST' if descending else 'ASC NULLS FIRST'}")
        measures = _blank_test_measures(shape)
        if not all(_reads_one_base(o) for o in measures):
            # The source can only test plain model measures for blank; a
            # measure written in the query is cut by the gateway (review A-7).
            return False
        having = ""
        if shape.remove_blank and measures and st.grain:
            tests = [f"{self._aggregate(b)} IS NOT NULL" for b in st.bases
                     if any(b in o.measure.bases for o in measures)]
            if tests:
                having = " HAVING " + " OR ".join(tests)
        text = [o.column for o, _d in keys if o.kind == "group" and o.type not in _ORDERED_AS_VALUES]
        if any(o.kind != "group" and o.type not in _ORDERED_AS_VALUES for o, _d in keys):
            return False  # a text measure: no column profile describes its order
        order_limit, limit = f"{having} ORDER BY {', '.join(parts)}", count
        if text:
            if self.execution.text_order is None:
                return False
            candidate = Statement(st.grain, st.where, st.bases, order_limit, limit)
            if not await self.execution.text_order(self._sql(candidate), list(dict.fromkeys(text))):
                return False
        st.order_limit, st.limit = order_limit, limit
        return True


class _Getter:
    """A row's base values (``get(base)``), its own context (ISINSCOPE,
    ISFILTERED), the members an iterator or RANKX lists, and the same row with
    one more column fixed (``at``), for an iterator's member (Bug-12845)."""

    def __init__(self, query: "DaxQuery", statements, results, indexed, kept, filters,
                 group_row_filters, values, memo) -> None:
        self.query, self.statements, self.results, self.indexed = query, statements, results, indexed
        self.kept, self.filters, self.values, self.memo = kept, filters, values, memo
        self.group_row_filters = group_row_filters

    def __call__(self, base: Base):
        if base.aggregation in ROW_CONTEXT:
            return self._context(base)
        key = self.query._key(self.kept, self.filters, self.group_row_filters, base)
        st = self.statements[key]
        hit = self.indexed.get(key, {}).get(tuple(self.values.get(c) for c in st.grain))
        return None if hit is None else hit.get(st.alias(base))

    def members(self, base: Base) -> list:
        """The values of ``base.measure`` in the rows of its statement that
        match this row on its grain: on the column itself too when the row is
        grouped by it and the listing keeps that (VALUES), not under ALL or
        ALLSELECTED."""
        key = self.query._key(self.kept, self.filters, self.group_row_filters, base)
        st = self.statements[key]
        column, ctx = base.measure, base.context
        own = column in self.kept and not ctx.remove_all and column not in _ungrouped(ctx, self.kept)
        match = tuple(c for c in st.grain if c != column or own)
        listing = self.memo.get(("members", key, column, match))
        if listing is None:  # the statement's rows by the matched columns, once (PBI-R1-F06)
            listing = {}
            for r in self.results.get(key, []):
                listing.setdefault(tuple(r.get(c) for c in match), []).append(r.get(column))
            self.memo[("members", key, column, match)] = listing
        return listing.get(tuple(self.values.get(c) for c in match), [])

    def at(self, column: str, value) -> "_Getter":
        return _Getter(self.query, self.statements, self.results, self.indexed,
                       self.kept, self.filters, self.group_row_filters,
                       {**self.values, column: value}, self.memo)

    def _context(self, base: Base) -> bool:
        ctx, column = base.context, base.measure
        grouped = column in self.kept and not ctx.remove_all and column not in _ungrouped(ctx, self.kept)
        if base.aggregation == "INSCOPE":
            return grouped
        # ISFILTERED: grouped, a query filter the context keeps, or a CALCULATE
        # condition (which ALL(table) does not remove when it follows it).
        kept_filters = () if ctx.remove_all else [f for f in self.filters if not f.columns & ctx.removed]
        return (grouped or any(column in f.columns for f in kept_filters)
                or any(column in f.columns for f in ctx.conditions))


def _ungrouped(ctx, kept) -> frozenset:
    """The row's grouping columns a context releases: ALL/REMOVEFILTERS of a
    column and ALLSELECTED (Bug-12845)."""
    return ctx.removed | ctx.unselected | (frozenset(kept) if ctx.unselect_all else frozenset())


# ---------------------------------------------------------------------------
# Rows
# ---------------------------------------------------------------------------

#: Tabular types whose values sort by value, not by text collation.
_ORDERED_AS_VALUES = frozenset({"int64", "double", "currency", "datetime", "boolean"})


def _reads_one_base(out: Output) -> bool:
    """A measure that is one governed value as is: a model measure, or one
    aggregation of one (``SUM(T[m])``). Its blank test is the source's."""
    if out.measure is None or len(out.measure.bases) != 1:
        return False
    if out.measure.model_measure is not None:
        return True
    expr = out.expr
    return bool(expr is not None and expr.kind == "call" and expr.name in _AGGREGATIONS
                and len(expr.items) == 1 and expr.items[0].kind == "column")


def _blank_test_measures(shape: Shape) -> list[Output]:
    """The measures whose all-blank removes a row: SUMMARIZECOLUMNS's own."""
    return [o for o in shape.outputs if o.kind == "measure" and not o.hidden
            and (shape.blank_fields is None or o.field in shape.blank_fields)]


def _grains(shape: Shape, maximum: int) -> list[tuple[list[str], dict[str, bool]]]:
    """Every subtotal level: the group columns kept and each flag's value."""
    levels = [range(len(r.units) + 1) for r in shape.rollups] or [range(1)]
    out = []
    for depth in itertools.product(*levels):
        if len(out) >= maximum:
            raise ValueError("DAX request requires too many governed statements in its subtotal grains.")
        dropped: set[str] = set()
        flags: dict[str, bool] = {}
        for rollup, kept in zip(shape.rollups, depth):
            for i, unit in enumerate(rollup.units):
                if i >= kept:
                    dropped |= set(unit)
                for column in unit:
                    flags[column] = i >= kept
        out.append(([c for c in shape.groups if c not in dropped], flags))
    # Analysis Services lists the grand total first.
    return sorted(out, key=lambda item: len(item[0]))


def _typed_value(value, kind: str | None):
    """Convert a router value to its declared tabular type."""
    if kind == "binary" and value is not None:
        return binary_bytes(value)
    if kind == "datetime" and isinstance(value, str) and value.strip():
        return DaxDate(value)
    if kind == "currency":
        return _exact_member(value)
    if kind not in ("int64", "double") or value is None or isinstance(value, (bool, int, float)):
        return value
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return value
    if kind == "int64" and number == number.to_integral_value():
        return int(number)
    return float(number)


def _exact_member(value) -> Decimal | None:
    if value is None:
        return None
    if isinstance(value, (Decimal, int, str)) and not isinstance(value, bool):
        try:
            number = Decimal(value)
        except InvalidOperation:
            pass
        else:
            if number.is_finite():
                return number
    raise ValueError("A DAX exact numeric member requires a finite, exact numeric source value.")


def _literal(value) -> str:
    if isinstance(value, bytes):
        return render_node(postgres_binary_literal(value), "postgresql")
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, (int, float)):
        return repr(value) if isinstance(value, float) else str(value)
    if isinstance(value, Decimal):
        token = format(value, "f")
        # A whole number outside INT64 needs an exact decimal token so the
        # router can emit the target's decimal literal instead of an integer.
        if "." not in token and not -(2 ** 63) <= value < 2 ** 63:
            return token + ".0"
        return token
    return quote_literal("postgresql", str(value))
