"""Table functions over answered tables (Bug-10554).

Power BI's visuals answer one ``SUMMARIZECOLUMNS`` (with its subtotal rows) and
then shape that answer with table functions: ``FILTER`` on a subtotal flag,
``SELECTCOLUMNS``, ``SUMMARIZE`` of a variable's table, ``NATURALLEFTOUTERJOIN``
and ``SUBSTITUTEWITHINDEX`` for a matrix, ``GROUPBY``, ``SAMPLE``, ``UNION`` and
``DISTINCT`` for a chart's data points, ``TOPN`` with a computed count, and
``ROW`` of values computed from those tables (``dax_table_values``). The shape
planner (``dax_shapes``) answers a table expression with governed SQL where it
can; ``TablePlanner`` plans the rest as these functions over the rows of the
governed tables they read. They select, join, group, number, count and order
rows the router returned; no measure is evaluated here. A column keeps the
lineage of the column it copies, and joins match on lineage, as in DAX. Blank
rules and types are the Analysis Services engine's
(``work/issue-group-28-evidence/p6-reference/``).
Specification: ``docs/architecture/architecture_dax-translation.md``.
"""
from __future__ import annotations

import itertools
from dataclasses import replace
from typing import Any, Awaitable, Callable

from .dax_ast import Node, Query
from .dax_measures import (
    _text, _truth, aggregate_values, common_result_type, numeric_promotion_needed, promote_numeric,
)
from .dax_rows import sorted_rows, start_at, top_rows
from .dax_shapes import Output, Shape, Shapes, answer_field, is_order_flag, order_descending
from .dax_table_values import Execute, Scalar, ValuePlanner
from .xmla_types import exact_member_priority

Row = dict[str, Any]
# The governed rows of a shape, as the shape planner answers them.
Answer = Callable[[Shape, Execute], Awaitable[list[Row]]]

# Table functions answered over answered rows when the shape planner refuses them.
_OPERATORS = {"FILTER", "SELECTCOLUMNS", "ADDCOLUMNS", "SUMMARIZE", "TOPN", "ROW", "DISTINCT"}
_OWN = {"NATURALLEFTOUTERJOIN", "SUBSTITUTEWITHINDEX", "GROUPBY", "SAMPLE", "UNION", "ADDMISSINGITEMS"}
_TABLE_FUNCTIONS = _OPERATORS | _OWN | {
    "SUMMARIZECOLUMNS", "VALUES", "ALL", "CALCULATETABLE", "KEEPFILTERS", "TREATAS"}
# GROUPBY's aggregations over CURRENTGROUP(); blank values are skipped.
_GROUP_AGGREGATIONS = {"MINX", "MAXX", "SUMX", "AVERAGEX", "COUNTX"}
_lineages = itertools.count()


def _new_lineage() -> str:
    return f"t{next(_lineages)}"


class Table:
    """A planned table: its columns, and its rows once answered (once per
    request, shared by every ``EVALUATE`` of a batch)."""

    def __init__(self, columns: list[Output]) -> None:
        self.columns = columns
        self._answered: tuple[Execute, list[Row]] | None = None

    async def rows(self, execute: Execute) -> list[Row]:
        if self._answered is None or self._answered[0] is not execute:
            self._answered = (execute, await self._rows(execute))
        return self._answered[1]

    async def _rows(self, execute: Execute) -> list[Row]:
        raise NotImplementedError


class _Governed(Table):
    def __init__(self, shape: Shape, answer: Answer) -> None:
        super().__init__([replace(o, lineage=f"col:{o.column}" if o.kind == "group" else _new_lineage())
                          for o in shape.visible()])
        self.shape, self.answer = shape, answer

    async def _rows(self, execute):
        return await self.answer(self.shape, execute)


class _Computed(Table):
    """A table computed from its sources by ``await make(*rows, execute)``."""

    def __init__(self, columns, sources: tuple[Table, ...], make) -> None:
        super().__init__(columns)
        self.sources, self.make = sources, make

    async def _rows(self, execute):
        return await self.make(*[await s.rows(execute) for s in self.sources], execute)


class TableQuery:
    """One ``EVALUATE`` answered by table functions over answered rows."""

    def __init__(self, table: Table, order: list[tuple[Output, bool]], start: list[Any], execution=None) -> None:
        self.table, self.order, self.start = table, order, start
        self.execution = execution

    def columns(self) -> list[tuple[str, str]]:
        return [(o.field, o.type) for o in self.table.columns]

    async def answer(self, execute: Execute) -> list[Row]:
        if self.execution is not None:
            execute = self.execution.bind(execute)
        rows = await self.table.rows(execute)
        if self.order:
            if self.start:
                rows = start_at(rows, self.order, self.start)
            rows = sorted_rows(rows, self.order)
        return [{o.field: row.get(o.field) for o in self.table.columns} for row in rows]


class TablePlanner(ValuePlanner):
    """Plans table expressions of one request; a variable is planned once."""

    def __init__(self, shapes: Shapes, answer: Answer, execution=None) -> None:
        self.shapes, self.names, self.answer = shapes, shapes.names, answer
        self.query: Query = shapes.query
        self._vars: dict[str, Table | Scalar] = {}
        self._planning: set[str] = set()
        self.execution = execution
        self.governed_shapes: list[Shape] = []

    def composes(self, node: Node) -> bool:
        """Whether *node* is a table function this planner answers."""
        node = _bare(node)
        return node.kind == "ident" or (node.kind == "call" and node.name in _OPERATORS | _OWN)

    def plan(self, query: Query, start: list[Any]) -> TableQuery:
        table = self.table(query.table)
        order = []
        for key, descending in query.order_by:
            found = self.find(table.columns, key)
            if found is None:
                raise ValueError("DAX ORDER BY names a column that is not in the answer.")
            order.append((found, descending))
        if len(start) > len(order):
            raise ValueError("START AT has more values than ORDER BY has keys.")
        return TableQuery(table, order, start, self.execution)

    # -- tables -----------------------------------------------------------
    def table(self, node: Node) -> Table:
        node = _bare(node)
        if node.kind == "ident" and node.name.upper() in self.query.vars:
            found = self.variable(node.name)
            if not isinstance(found, Table):
                raise ValueError(f"DAX variable {node.name} is a value, not a table.")
            return found
        if node.kind == "call" and node.name in _OWN:
            return getattr(self, f"_{node.name.lower()}")(list(node.items))
        try:
            shape = self.shapes.build(node)
        except ValueError:
            if node.kind == "call" and node.name in _OPERATORS:
                return self._operator(node.name, list(node.items))
            raise
        self.governed_shapes.append(shape)
        return _Governed(shape, self.answer)

    def variable(self, name: str) -> Table | Scalar:
        key = name.upper()
        if key not in self._vars:
            if key in self._planning:
                raise ValueError(f"DAX variable {name} refers to itself.")
            self._planning.add(key)
            try:
                expr = self.query.vars[key]
                self._vars[key] = self.table(expr) if self._is_table(expr) else self.scalar(expr, None)
            finally:
                self._planning.discard(key)
        return self._vars[key]

    def _is_table(self, node: Node) -> bool:
        node = _bare(node)
        if node.kind == "ident" and node.name.upper() in self.query.vars:
            return self._is_table(self.query.vars[node.name.upper()])
        return node.kind == "table_ctor" or (node.kind == "call" and node.name in _TABLE_FUNCTIONS)

    def _operator(self, name: str, args: list[Node]) -> Table:
        if name == "ROW":
            return self._row(args)
        if name == "TOPN" and len(args) >= 2:
            return self._topn(args)
        if not args or name == "TOPN":
            raise ValueError(f"Unsupported form of DAX {name}().")
        source = self.table(args[0])
        if name == "FILTER" and len(args) == 2:
            test = self.scalar(args[1], source.columns)

            async def make(rows, execute):
                return [r for r in rows if _truth(await test.compute(execute, r))]
            return _Computed(source.columns, (source,), make)
        if name in ("SELECTCOLUMNS", "ADDCOLUMNS"):
            return self._columns(name, source, args[1:])
        if name == "SUMMARIZE":
            return self._summarize(source, args[1:])
        if name == "DISTINCT" and len(args) == 1:
            async def make(rows, _execute):
                return _distinct(rows, source.columns)
            return _Computed(source.columns, (source,), make)
        raise ValueError(f"Unsupported form of DAX {name}().")

    def _row(self, args: list[Node]) -> Table:
        items = self._pairs(args, None, [])

        async def make(execute):
            return [{o.field: await s.compute(execute, None) for o, s in items}]
        return _Computed([o for o, _s in items], (), make)

    def _columns(self, name: str, source: Table, args: list[Node]) -> Table:
        kept = list(source.columns) if name == "ADDCOLUMNS" else []
        items = self._pairs(args, source.columns, kept)

        async def make(rows, execute):
            return [{**{o.field: r.get(o.field) for o in kept},
                     **{o.field: await s.compute(execute, r) for o, s in items}} for r in rows]
        return _Computed(kept + [o for o, _s in items], (source,), make)

    def _pairs(self, args, columns, existing) -> list[tuple[Output, Scalar]]:
        """Named columns: a column reference keeps its lineage; anything else
        is a value computed per row (or once, with no row)."""
        if len(args) % 2:
            raise ValueError("DAX column names and expressions must come in pairs.")
        fields = {o.field.casefold() for o in existing}
        named = []
        for label, expr in zip(args[0::2], args[1::2]):
            if label.kind != "string" or not str(label.value):
                raise ValueError("DAX column names must be quoted strings.")
            name = answer_field(str(label.value)) if columns is not None else f"[{label.value}]"
            if name.casefold() in fields:
                raise ValueError(f'DAX name "{label.value}" is used twice.')
            fields.add(name.casefold())
            named.append((name, expr))
        items = []
        for name, expr in named:
            found = self.find(columns, expr)
            if found is not None:
                items.append((replace(found, field=name, hidden=False), self.value(found)))
            else:
                value = self.scalar(expr, columns)
                items.append((Output(name, value.type, "measure", lineage=_new_lineage(), blank=value.blank), value))
        return items

    def _summarize(self, source: Table, args: list[Node]) -> Table:
        keys = []
        for arg in args:
            found = self.find(source.columns, arg) if arg.kind == "column" else None
            if found is None:
                raise ValueError(
                    "SUMMARIZE over a variable's table is answered for the table's columns only; "
                    f"'{arg.text[:60]}' is not one."
                )
            keys.append(found)

        async def make(rows, _execute):
            return _distinct(rows, keys)
        return _Computed(keys, (source,), make)

    def _topn(self, args: list[Node]) -> Table:
        count = self.scalar(args[0], None)
        source = self.table(args[1])
        keys = self._order(source, args[2:], default_descending=True)
        if not keys:
            keys = [(self.value(o), False) for o in source.columns if o.kind == "group"]

        async def make(rows, execute):
            n = await count.compute(execute, None)
            return await _cut(rows, keys, execute, max(0 if n is None else int(float(n)), 0))
        return _Computed(source.columns, (source,), make)

    def _order(self, source: Table, rest: list[Node], *, default_descending: bool) -> list[tuple[Scalar, bool]]:
        rest, keys = list(rest), []
        while rest:
            key = self.scalar(rest.pop(0), source.columns)
            descending = order_descending(rest.pop(0)) if rest and is_order_flag(rest[0]) else default_descending
            keys.append((key, descending))
        return keys

    def _naturalleftouterjoin(self, args) -> Table:
        if len(args) != 2:
            raise ValueError("NATURALLEFTOUTERJOIN needs two tables.")
        left, right = self.table(args[0]), self.table(args[1])
        common = _common(left, right, "NATURALLEFTOUTERJOIN")
        extra = [o for o in right.columns if _join_key(o) not in common]
        clash = {o.field.casefold() for o in left.columns} & {o.field.casefold() for o in extra}
        if clash:
            raise ValueError(f"NATURALLEFTOUTERJOIN tables both have the column {sorted(clash)[0]}.")
        lkey, rkey = _fields(left, common), _fields(right, common)

        async def make(lrows, rrows, _execute):
            matches: dict[tuple, list[Row]] = {}
            for r in rrows:
                matches.setdefault(tuple(r.get(f) for f in rkey), []).append(r)
            return [{**l, **{o.field: r.get(o.field) for o in extra}}
                    for l in lrows for r in matches.get(tuple(l.get(f) for f in lkey), [{}])]
        return _Computed(left.columns + extra, (left, right), make)

    def _substitutewithindex(self, args) -> Table:
        if len(args) < 3 or args[1].kind != "string":
            raise ValueError("SUBSTITUTEWITHINDEX needs a table, a column name, an index table and its order.")
        source, index = self.table(args[0]), self.table(args[2])
        common = _common(source, index, "SUBSTITUTEWITHINDEX")
        keys = self._order(index, list(args[3:]), default_descending=False)
        skey, ikey = _fields(source, common), _fields(index, common)
        kept = [o for o in source.columns if _join_key(o) not in common]
        out = Output(f"[{args[1].value}]", "int64", "measure", lineage=_new_lineage())

        async def make(rows, irows, execute):
            position: dict[tuple, int] = {}
            for i, r in enumerate(await _cut(irows, keys, execute, None) if keys else irows):
                position.setdefault(tuple(r.get(f) for f in ikey), i)
            # Rows with no index row are dropped (a semi-join).
            return [{**{o.field: r.get(o.field) for o in kept}, out.field: position[k]}
                    for r in rows if (k := tuple(r.get(f) for f in skey)) in position]
        return _Computed(kept + [out], (source, index), make)

    def _groupby(self, args) -> Table:
        """``GROUPBY(table, column..., "name", MINX(CURRENTGROUP(), expr), ...)``."""
        if not args:
            raise ValueError("GROUPBY needs a table.")
        source = self.table(args[0])
        rest, keys = list(args[1:]), []
        while rest and rest[0].kind == "column":
            found = self.find(source.columns, rest.pop(0))
            if found is None:
                raise ValueError("GROUPBY groups by the columns of its table.")
            keys.append(found)
        if len(rest) % 2:
            raise ValueError("DAX column names and expressions must come in pairs.")
        aggregates = []
        for label, expr in zip(rest[0::2], rest[1::2]):
            if (label.kind != "string" or expr.kind != "call" or expr.name not in _GROUP_AGGREGATIONS
                    or len(expr.items) != 2 or expr.items[0].kind != "call"
                    or expr.items[0].name != "CURRENTGROUP"):
                raise ValueError("GROUPBY is answered for MINX, MAXX, SUMX, AVERAGEX and COUNTX over CURRENTGROUP().")
            value = self.scalar(expr.items[1], source.columns)
            kind = {"COUNTX": "int64", "AVERAGEX": "double"}.get(expr.name, value.type)
            aggregates.append((Output(f"[{label.value}]", kind, "measure", lineage=_new_lineage()),
                               expr.name, value))

        async def make(rows, execute):
            groups: dict[tuple, tuple[Row, list[Row]]] = {} if keys else {(): ({}, [])}
            for r in rows:
                key = {k.field: r.get(k.field) for k in keys}
                representative, group = groups.setdefault(tuple(key.values()), (key, []))
                _merge_exact_keys(representative, key)
                group.append(r)
            return [{**key,
                     **{o.field: aggregate_values(fn, [await v.compute(execute, r) for r in group], o.type)
                        for o, fn, v in aggregates}}
                    for key, group in groups.values()]
        return _Computed(keys + [o for o, _f, _v in aggregates], (source,), make)

    def _sample(self, args) -> Table:
        """``SAMPLE(n, table, order, ...)``: every row when the table has at
        most *n*; a larger table is refused (the engine's choice of rows is
        not documented)."""
        if len(args) < 2:
            raise ValueError("SAMPLE needs a number of rows and a table.")
        count = self.scalar(args[0], None)
        source = self.table(args[1])
        keys = self._order(source, args[2:], default_descending=False)

        async def make(rows, execute):
            n = await count.compute(execute, None)
            if n is not None and len(rows) > int(float(n)):
                raise ValueError(
                    f"DAX SAMPLE of {len(rows)} rows into {int(float(n))} is not answered by this server.")
            return await _cut(rows, keys, execute, None) if keys else rows
        return _Computed(source.columns, (source,), make)

    def _addmissingitems(self, args) -> Table:
        """``ADDMISSINGITEMS(column..., table, ROLLUPISSUBTOTAL(...)|column..., filter...)``
        ("show items with no data"): the table, plus a row with blank values
        for each combination of the columns that exists under the filters and
        has no detail row. The combinations are a governed query."""
        rest = list(args)
        shown = []
        while rest and rest[0].kind == "column":
            shown.append(rest.pop(0))
        if not shown or not rest:
            raise ValueError("ADDMISSINGITEMS needs columns and a table.")
        source = self.table(rest.pop(0))
        flags, filters = [], []
        for arg in rest:
            if arg.kind == "call" and arg.name == "ROLLUPISSUBTOTAL":
                flags += [self.find(source.columns, a) for a in arg.items[1::2]]
            elif arg.kind == "column":
                continue  # a grouping column: its rows are already in the table
            else:
                filters.append(arg)
        if any(f is None for f in flags):
            raise ValueError("ADDMISSINGITEMS names a subtotal flag that is not in its table.")
        keys = [self.find(source.columns, c) for c in shown]
        if any(k is None for k in keys):
            raise ValueError("ADDMISSINGITEMS shows columns that are not in its table.")
        domain = self.table(Node("call", name="SUMMARIZECOLUMNS", items=tuple(shown + filters),
                                 text="ADDMISSINGITEMS domain"))
        dkeys = [next(o.field for o in domain.columns if o.lineage == k.lineage) for k in keys]

        async def make(rows, drows, _execute):
            present = {tuple(r.get(k.field) for k in keys) for r in rows
                       if not any(r.get(f.field) for f in flags)}
            missing = [tuple(d.get(f) for f in dkeys) for d in drows]
            added = [{**{k.field: v for k, v in zip(keys, combo)}, **{f.field: False for f in flags}}
                     for combo in missing if combo not in present]
            return rows + added
        return _Computed(source.columns, (source, domain), make)

    def _union(self, args) -> Table:
        tables = [self.table(a) for a in args]
        if len(tables) < 2 or len({len(t.columns) for t in tables}) != 1:
            raise ValueError("UNION needs two or more tables with the same number of columns.")
        columns = []
        for operands in zip(*(table.columns for table in tables)):
            types = {column.type for column in operands if not column.blank}
            if len(types) < 2:
                common_type = next(iter(types), operands[0].type)
            elif types <= {"int64", "double", "currency"}:
                common_type = common_result_type(list(types))
            else:
                common_type = "string"
            columns.append(replace(operands[0], type=common_type, blank=not types))

        async def make(*parts):
            out = []
            for table, rows in zip(tables, parts[:-1]):
                out.extend({
                    output.field: _union_value(value, source, output)
                    for output, source in zip(columns, table.columns)
                    for value in (row.get(source.field),)
                } for row in rows)
            return out
        return _Computed(columns, tuple(tables), make)


def _union_value(value, source: Output, output: Output):
    if value is None or source.type == output.type:
        return value
    if output.type == "string":
        return _text(value)
    # Exact dimension members still participate in downstream member identity,
    # ordering and filtering. Only a calculated value is converted by promotion.
    if numeric_promotion_needed(source.type, output.type):
        return promote_numeric(value, output.type)
    return value


def _bare(node: Node) -> Node:
    """``KEEPFILTERS(table)`` outside a filter argument is the table."""
    while node.kind == "call" and node.name == "KEEPFILTERS" and len(node.items) == 1:
        node = node.items[0]
    return node


def _distinct(rows: list[Row], keys: list[Output]) -> list[Row]:
    seen: dict[tuple, Row] = {}
    for r in rows:
        key = {k.field: r.get(k.field) for k in keys}
        _merge_exact_keys(seen.setdefault(tuple(key.values()), key), key)
    return list(seen.values())


def _merge_exact_keys(representative: Row, equal_key: Row) -> None:
    """Keep exact member carriers from every equal row, independently by column."""
    for field, value in equal_key.items():
        if exact_member_priority(value) > exact_member_priority(representative[field]):
            representative[field] = value


def _join_key(out: Output) -> tuple[str, str]:
    return out.lineage, out.field.casefold()


def _fields(table: Table, keys: list[tuple[str, str]]) -> list[str]:
    return [next(o.field for o in table.columns if _join_key(o) == key) for key in keys]


def _common(left: Table, right: Table, function: str) -> list[tuple[str, str]]:
    """The join columns: those both tables hold under the same name and of the
    same lineage (a renamed copy is not one, as in the engine)."""
    theirs = {_join_key(o) for o in right.columns}
    common = [_join_key(o) for o in left.columns if _join_key(o) in theirs]
    if not common:
        raise ValueError(f"{function} tables have no column in common.")
    return common


async def _cut(rows: list[Row], keys: list[tuple[Scalar, bool]], execute: Execute, count: int | None) -> list[Row]:
    """*rows* ordered by computed *keys*; the first *count* and their ties."""
    keyed = [{**{f"__k{i}": await k.compute(execute, r) for i, (k, _d) in enumerate(keys)}, "__row": n}
             for n, r in enumerate(rows)]
    outs = [(Output(f"__k{i}", k.type, "measure"), d) for i, (k, d) in enumerate(keys)]
    chosen = sorted_rows(keyed, outs) if count is None else top_rows(keyed, outs, count)
    return [rows[w["__row"]] for w in chosen]
