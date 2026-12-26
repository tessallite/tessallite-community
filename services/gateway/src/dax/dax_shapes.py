"""Table expressions of a DAX query as answer shapes (Bug-10554).

``Shapes.build`` reads the table expression after ``EVALUATE`` (and the
tables it uses) into a ``Shape``: the group columns, subtotal levels, filters,
answer columns and row operations the planner (``dax_plan``) answers with
governed SQL. Only the shapes in the specification are read; anything else is
refused with the reason. Specification:
``docs/architecture/architecture_dax-translation.md``.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from .dax_ast import Node, Query, decimal_literal
from .dax_filters import Filter, Names, column_table, condition, treatas
from .dax_measures import Compiler, Measure, deref
from .tabular_model import TabularModel

_SHAPES = {"SUMMARIZECOLUMNS", "SUMMARIZE", "TOPN", "ADDCOLUMNS", "SELECTCOLUMNS",
           "VALUES", "DISTINCT", "ROW", "FILTER", "CALCULATETABLE", "KEEPFILTERS", "ALL"}


@dataclass
class Output:
    """One answer column (``hidden`` ones only order or filter rows)."""

    field: str
    type: str
    kind: str  # "group", "flag" or "measure"
    column: str = ""
    measure: Measure | None = None
    hidden: bool = False
    expr: Node | None = None
    # Which column this one descends from, for joins of table functions
    # (``dax_tables``): copies of a column keep it.
    lineage: str = ""
    blank: bool = False


@dataclass
class Rollup:
    """Subtotal levels: each unit (a column, or a ``ROLLUPGROUP`` of columns)
    is rolled up with the units after it."""

    units: list[list[str]]
    flags: list[str]


@dataclass
class Pending:
    """A filter table answered by its own governed query first (a value
    filter or a top-N filter): its rows' group values become the filter."""

    shape: "Shape"


@dataclass
class Shape:
    groups: list[str] = field(default_factory=list)
    rollups: list[Rollup] = field(default_factory=list)
    filters: list[Filter] = field(default_factory=list)
    pending: list[Pending] = field(default_factory=list)
    outputs: list[Output] = field(default_factory=list)
    remove_blank: bool = False
    single_row: bool = False
    group_row_filters: list[Filter] = field(default_factory=list)
    row_filters: list[Measure] = field(default_factory=list)
    topn: tuple[int, list[tuple[Output, bool]]] | None = None
    # The measures SUMMARIZECOLUMNS itself returned: only they decide blank-row
    # removal; ADDCOLUMNS added later does not (review A-5).
    blank_fields: frozenset[str] | None = None

    def visible(self) -> list[Output]:
        return [o for o in self.outputs if not o.hidden]

    def output(self, label: str) -> Output | None:
        for o in self.outputs:
            if o.field.casefold() == f"[{label}]".casefold():
                return o
        return None


class Shapes:
    def __init__(self, query: Query, names: Names, model: TabularModel) -> None:
        self.query, self.names, self.model = query, names, model
        self.compiler = Compiler(names, query.measures, query.vars, self._column_type)

    # -- tables ---------------------------------------------------------
    def build(self, node: Node) -> Shape:
        node = self._deref(node)
        if node.kind != "call" or node.name not in _SHAPES:
            raise ValueError(
                f"EVALUATE needs a table expression this server answers; found "
                f"'{node.text[:80]}'."
            )
        name, args = node.name, node.items
        if name == "SUMMARIZECOLUMNS":
            return self._summarize_columns(args)
        if name in ("VALUES", "DISTINCT", "ALL") and len(args) == 1 and args[0].kind == "column":
            shape = Shape()
            self._group(shape, self.names.column(args[0]))
            return shape
        if name == "ROW":
            shape = Shape(single_row=True)
            self._named(shape, args)
            return shape
        if name == "SUMMARIZE" and args:
            self._model_table(args[0])
            shape = Shape()
            rest = list(args[1:])
            while rest and rest[0].kind == "column":
                self._group(shape, self.names.column(rest.pop(0)))
            self._named(shape, rest)
            return shape
        if name == "TOPN" and len(args) >= 2:
            return self._topn(args)
        if name == "FILTER" and len(args) == 2:
            shape = self.build(args[0])
            _refuse_after(shape, "FILTER", topn=True, rollups=True)
            self._filter_rows(shape, args[1])
            return shape
        if name == "CALCULATETABLE" and args:
            shape = self.build(args[0])
            _refuse_after(shape, "CALCULATETABLE", topn=True, pending=True)
            for mod in args[1:]:
                target = self._deref(mod)
                if target.kind == "call" and target.name in ("ALL", "REMOVEFILTERS", "ALLNOBLANKROW"):
                    raise ValueError(
                        f"CALCULATETABLE with {target.name}() is not answered by this server."
                    )
                self._add_filter(shape, self.filter_table(mod), outer=True)
            return shape
        if name == "KEEPFILTERS" and len(args) == 1:
            return self.build(args[0])
        if name == "ADDCOLUMNS" and args:
            shape = self.build(args[0])
            self._named(shape, args[1:])
            return shape
        if name == "SELECTCOLUMNS" and args:
            return self._select_columns(self.build(args[0]), args[1:])
        raise ValueError(f"Unsupported form of DAX {name}().")

    def _deref(self, node: Node) -> Node:
        return deref(node, self.query.vars)

    def _model_table(self, node: Node) -> None:
        # VALUES('T') and ALL('T') of the one table are its rows.
        if node.kind == "call" and node.name in ("VALUES", "ALL") and len(node.items) == 1:
            node = node.items[0]
        if node.kind not in ("table", "ident"):
            raise ValueError("SUMMARIZE reads the model's table; name it first.")
        self.names.table(node.name)

    def _summarize_columns(self, args) -> Shape:
        shape = Shape(remove_blank=True)
        args = list(args)
        ignored: set[str] = set()
        while args:
            arg = args.pop(0)
            if arg.kind == "column":
                self._group(shape, self.names.column(arg))
            elif arg.kind == "call" and arg.name == "ROLLUPADDISSUBTOTAL":
                self._rollup(shape, arg.items)
            elif arg.kind == "string":
                if not args:
                    raise ValueError(f'DAX name "{arg.value}" has no expression.')
                expr = args.pop(0)
                if expr.kind == "call" and expr.name == "IGNORE" and len(expr.items) == 1:
                    # IGNORE(m): m takes no part in removing all-blank rows.
                    ignored.add(self._measure(shape, str(arg.value), expr.items[0]).field)
                else:
                    self._measure(shape, str(arg.value), expr)
            else:
                self._add_filter(shape, self.filter_table(arg))
        if shape.rollups:
            # Analysis Services lists the subtotal flags after the group columns.
            flags = [o for o in shape.outputs if o.kind == "flag"]
            rest = [o for o in shape.outputs if o.kind != "flag"]
            groups = [o for o in rest if o.kind == "group"]
            shape.outputs = groups + flags + [o for o in rest if o.kind != "group"]
        shape.blank_fields = frozenset(o.field for o in shape.outputs if o.kind == "measure" and o.field not in ignored)
        return shape

    def _rollup(self, shape: Shape, items) -> None:
        refused = "ROLLUPADDISSUBTOTAL needs column (or ROLLUPGROUP) and flag-name pairs."
        if not items or len(items) % 2:
            raise ValueError(refused)
        rollup = Rollup([], [])
        for unit_node, flag in zip(items[0::2], items[1::2]):
            if unit_node.kind == "column":
                nodes = [unit_node]
            elif unit_node.kind == "call" and unit_node.name == "ROLLUPGROUP" and unit_node.items                     and all(i.kind == "column" for i in unit_node.items):
                nodes = list(unit_node.items)
            else:
                raise ValueError(refused)
            if flag.kind != "string":
                raise ValueError(refused)
            unit = [self.names.column(n) for n in nodes]
            for column in unit:
                self._group(shape, column)
            rollup.units.append(unit)
            rollup.flags.append(str(flag.value))
            shape.outputs.append(Output(f"[{flag.value}]", "boolean", "flag", column=unit[0]))
        shape.rollups.append(rollup)

    def _group(self, shape: Shape, column: str) -> None:
        if column in shape.groups:
            return
        shape.groups.append(column)
        model_column = self.model.column(column)
        reference = model_column.reference_name if model_column else column
        shape.outputs.append(Output(
            f"{self.model.table_name}[{reference}]",
            model_column.type if model_column else "string", "group", column=column,
        ))

    def _named(self, shape: Shape, args) -> None:
        if len(args) % 2:
            raise ValueError("DAX column names and expressions must come in pairs.")
        for label, expr in zip(args[0::2], args[1::2]):
            if label.kind != "string" or not str(label.value):
                raise ValueError("DAX column names must be quoted strings.")
            self._measure(shape, str(label.value), expr)

    def _measure(self, shape: Shape, label: str, expr: Node, hidden: bool = False) -> Output:
        if shape.output(label) is not None and not hidden:
            raise ValueError(f'DAX name "{label}" is used twice.')
        measure = self.compiler.compile(expr)
        type_key = measure.result_type
        blank = type_key == "blank"
        type_key = "double" if blank else type_key
        out = Output(f"[{label}]", type_key, "measure", measure=measure, hidden=hidden, expr=expr, blank=blank)
        shape.outputs.append(out)
        return out

    def _column_type(self, node: Node) -> str | None:
        column = self.model.column(self.names.column(node))
        return column.type if column is not None else None

    def _key(self, shape: Shape, node: Node) -> Output:
        """An ordering key: an answer column, a group column, or a measure."""
        if node.kind == "column" and node.table is None and shape.output(node.name) is not None:
            return shape.output(node.name)
        if node.kind == "column" and self.names.measure(node.name) is None                 and node.name.upper() not in self.query.measures:
            column = self.names.column(node)
            for o in shape.outputs:
                if o.kind == "group" and o.column == column:
                    return o
            raise ValueError(f"DAX ordering column '{node.text}' is not in the table.")
        return self._measure(shape, f"__key{len(shape.outputs)}", node, hidden=True)

    def _topn(self, args) -> Shape:
        count = args[0]
        if count.kind != "number" or float(count.value) < 0:
            raise ValueError("TOPN needs a number of rows.")
        shape = self.build(args[1])
        _refuse_after(shape, "TOPN", topn=True)
        keys: list[tuple[Output, bool]] = []
        rest = list(args[2:])
        while rest:
            key = self._key(shape, rest.pop(0))
            # TOPN orders descending unless told otherwise.
            descending = order_descending(rest.pop(0)) if rest and is_order_flag(rest[0]) else True
            keys.append((key, descending))
        if not keys:
            keys = [(o, False) for o in shape.outputs if o.kind == "group"]
        shape.topn = (int(float(count.value)), keys)
        return shape

    def _select_columns(self, shape: Shape, args) -> Shape:
        if len(args) % 2:
            raise ValueError("SELECTCOLUMNS needs name and expression pairs.")
        for o in shape.outputs:
            o.hidden = True
        for label, expr in zip(args[0::2], args[1::2]):
            if label.kind != "string":
                raise ValueError("DAX column names must be quoted strings.")
            if expr.kind == "column" and self.names.measure(expr.name) is None:
                column = self.names.column(expr)
                source = next((o for o in shape.outputs if o.kind == "group" and o.column == column), None)
                if source is None:
                    raise ValueError(f"SELECTCOLUMNS column '{expr.text}' is not in the table.")
                shape.outputs.append(Output(answer_field(str(label.value)), source.type, "group", column=column))
            else:
                self._measure(shape, str(label.value), expr)
        return shape

    def _filter_rows(self, shape: Shape, cond: Node) -> None:
        """FILTER keeps rows of its input table."""
        predicate = self._group_condition(shape, cond)
        if predicate is not None:
            measures = [o.measure for o in shape.outputs if o.measure is not None]
            if any(
                base.context.unselect_all or base.context.unselected or base.aggregation == "ISFILTERED"
                for measure in (*measures, *shape.row_filters)
                for base in measure.bases
            ):
                # Restrict the answer's group keys while preserving the input
                # table's filter context for its measures.
                shape.group_row_filters.extend(
                    predicate if term is cond else condition(term, self.names)
                    for term in _conjuncts(cond)
                )
            else:
                self._add_filter(shape, [predicate])
            return
        # A named answer column reads as its own expression.
        named = {
            o.field[1:-1].upper(): o.expr for o in shape.outputs
            if o.kind == "measure" and not (
                o.expr.kind == "column" and o.expr.name.upper() == o.field[1:-1].upper()
            )
        }
        compiler = Compiler(self.names, {**self.query.measures, **named}, self.query.vars, self._column_type)
        # A mixed FILTER can narrow group keys before evaluating its measures.
        # Keep those predicates out of the measures' input filter context.
        group_filters = []
        residual = []
        for term in _conjuncts(cond):
            group_filter = self._group_condition(shape, term) if term is not cond else None
            if group_filter is not None:
                group_filters.append(group_filter)
            else:
                residual.append(term)
        if group_filters:
            shape.group_row_filters.extend(group_filters)
            shape.row_filters.extend(compiler.compile(term) for term in residual)
        else:
            shape.row_filters.append(compiler.compile(cond))

    def _group_condition(self, shape: Shape, node: Node) -> Filter | None:
        try:
            predicate = condition(node, self.names)
        except ValueError:
            return None
        if predicate.columns <= set(shape.groups) and not self._reads_measure(node, shape):
            return predicate
        return None

    # -- filter tables --------------------------------------------------
    def filter_table(self, node: Node) -> list[Filter] | Pending:
        node = self._deref(node)
        if node.kind == "call" and node.name == "KEEPFILTERS" and len(node.items) == 1:
            return self.filter_table(node.items[0])
        if node.kind == "call" and node.name == "TREATAS":
            return [treatas(node, self.names)]
        if node.kind == "call" and node.name in ("VALUES", "DISTINCT", "ALL", "ALLNOBLANKROW", "REMOVEFILTERS"):
            args = node.items
            if not args and node.name in ("ALL", "REMOVEFILTERS"):
                return []
            if len(args) == 1 and args[0].kind in ("table", "ident"):
                self.names.table(args[0].name, allow_hierarchy=False)
            elif args and all(a.kind == "column" for a in args) and (
                    len(args) == 1 or node.name in ("ALL", "ALLNOBLANKROW", "REMOVEFILTERS")):
                for arg in args:
                    self.names.column(arg)
            else:
                raise ValueError(f"Unsupported form of DAX filter table '{node.text[:80]}'.")
            return []  # every value: no filter
        if node.kind == "call" and node.name == "TOPN":
            return Pending(self.build(node))
        if node.kind == "call" and node.name == "FILTER" and len(node.items) == 2:
            source = self._deref(node.items[0])
            inner = source.items[0] if source.kind == "call" and source.name == "KEEPFILTERS" else source
            inner = self._deref(inner)
            if inner.kind == "call" and inner.name in ("SUMMARIZECOLUMNS", "SUMMARIZE", "TOPN", "ADDCOLUMNS"):
                return Pending(self.build(node))
            column_table(source, self.names)
            if self._reads_measure(node.items[1]):
                # A test on measures over a column's values is a value filter
                # table too (Power BI's visuals, Bug-10554).
                return Pending(self.build(node))
            return [condition(node.items[1], self.names)]
        if node.kind in ("binary", "unary") or (node.kind == "call" and node.name in ("AND", "OR", "NOT", "ISBLANK")):
            return [condition(node, self.names)]
        raise ValueError(f"Unsupported DAX filter '{node.text[:80]}'.")

    def _reads_measure(self, node: Node, shape: Shape | None = None) -> bool:
        """Whether an expression names a measure or a named answer column."""
        if node.kind == "column" and (shape is None or node.table is None):
            return (
                self.names.measure(node.name) is not None or node.name.upper() in self.query.measures
                or (shape is not None and shape.output(node.name) is not None)
            )
        children = [*node.items, *(value for _, value in node.vars or ())]
        return any(self._reads_measure(child, shape) for child in children)

    def _add_filter(self, shape: Shape, found: list[Filter] | Pending, outer: bool = False) -> None:
        if isinstance(found, Pending):
            shape.pending.append(found)
            return
        for flt in found:
            if outer and any(f.columns & flt.columns for f in shape.filters):
                raise ValueError(
                    "CALCULATETABLE filters a column the table already filters; "
                    "this server does not combine them."
                )
            shape.filters.append(flt)


def _conjuncts(node: Node):
    # A disjunction must stay intact when some keys are outside the measure's grain.
    if (node.kind, node.name) in (("binary", "&&"), ("call", "AND")) and len(node.items) == 2:
        for term in node.items:
            yield from _conjuncts(term)
    else:
        yield node


def answer_field(label: str) -> str:
    """The answer column a SELECTCOLUMNS name makes: ``'T'[c]`` or ``T[c]``
    names the column ``T[c]`` (as Power BI writes it), anything else ``[name]``."""
    match = _COLUMN_LABEL.match(label)
    if not match:
        return f"[{label}]"
    table = match.group(2) or match.group(1).replace("''", "'")
    return f"{table}[{match.group(3)}]"


_COLUMN_LABEL = re.compile(r"^(?:'((?:[^']|'')+)'|([^'\[\]]+))\[([^\]]+)\]$")


def literal_value(node: Node) -> Any:
    """A DAX literal as a value to compare answer rows with (START AT)."""
    if node.kind == "number" and isinstance(node.value, float):
        return decimal_literal(node)
    if node.kind in ("number", "string"):
        return node.value
    if node.kind == "unary" and node.name == "-" and node.items[0].kind == "number":
        value = literal_value(node.items[0])
        return value.copy_negate() if isinstance(value, Decimal) else -value
    if node.kind == "call" and node.name in ("BLANK", "TRUE", "FALSE") and not node.items:
        return {"BLANK": None, "TRUE": True, "FALSE": False}[node.name]
    raise ValueError(f"START AT needs literal values; found '{node.text[:60]}'.")


def is_order_flag(node: Node) -> bool:
    """An order argument: ASC/DESC, 0/1, or TRUE/FALSE (review A-6)."""
    return node.kind in ("number", "direction") or (
        node.kind == "call" and node.name in ("TRUE", "FALSE") and not node.items
    )


def order_descending(flag: Node) -> bool:
    """Whether an order argument means descending: DESC, 0 or FALSE."""
    if flag.kind == "direction":
        return flag.name == "DESC"
    if flag.kind == "call":  # TRUE (1) ascending, FALSE (0) descending
        return flag.name == "FALSE"
    return float(flag.value) == 0


def _refuse_after(shape: Shape, operator: str, *, topn: bool = False,
                  rollups: bool = False, pending: bool = False) -> None:
    """Refuse an operator over a table whose operation order the planner
    cannot keep (it applies filters, then subtotals, then the TOPN cut):
    nothing is answered in the wrong order (review A-5)."""
    if topn and shape.topn is not None:
        raise ValueError(f"DAX {operator} over a TOPN result is not answered by this server.")
    if rollups and shape.rollups:
        raise ValueError(f"DAX {operator} over a table with subtotal rows is not answered by this server.")
    if pending and shape.pending:
        raise ValueError(f"DAX {operator} over a table filtered by another table is not answered by this server.")
