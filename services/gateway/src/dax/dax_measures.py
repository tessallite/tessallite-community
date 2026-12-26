"""Measures in a DAX query and the values they need (Bug-10554).

A measure expression is compiled into the governed base values it reads (a
model measure in a filter context) and a function that computes the
expression from those values. The base values come from governed SQL; this
module applies only the arithmetic the client wrote, by DAX's rules for blank
values (owner answer 11; values taken from the Analysis Services engine,
``work/issue-group-28-evidence/p4-reference/p4_blank_*.xml``).
Specification: ``docs/architecture/architecture_dax-translation.md``.
"""
from __future__ import annotations

import math
import operator
from datetime import datetime, time, timedelta
from dataclasses import dataclass, field, replace
from decimal import Decimal, ROUND_HALF_UP, localcontext
from typing import Any, Callable

from .dax_ast import Node, decimal_literal
from .dax_filters import Filter, Names, column_table, condition, treatas
from .tabular_model import tabular_measure_type
from .xmla_types import ExactIntegerMember, currency_value, exact_member_priority

# A value of one row: the governed base values are read through ``get``.
Get = Callable[["Base"], Any]
Compiled = Callable[[Get], Any]


@dataclass(frozen=True)
class _CompiledDecimal:
    """A Double for evaluation, with its exact spelling for comparisons."""

    value: float
    exact: Decimal

    def __call__(self, _get: Get) -> float:
        return self.value


def _exact_literal(operand: Compiled) -> Decimal | None:
    return operand.exact if isinstance(operand, _CompiledDecimal) else None


_AGGREGATIONS = {"SUM": "SUM", "AVERAGE": "AVG", "MIN": "MIN", "MAX": "MAX",
                 "COUNT": "COUNT", "DISTINCTCOUNT": "COUNT_DISTINCT"}
_TOTALS = {"TOTALYTD": "ytd", "TOTALQTD": "qtd", "TOTALMTD": "mtd"}
# A CALCULATE filter that reads the model's period measure. Only functions
# whose DAX meaning equals a variant kind are answered (review A-8):
# PREVIOUSYEAR/QUARTER/MONTH mean the whole previous period, which no variant
# holds, and are refused.
_PERIODS = {"SAMEPERIODLASTYEAR": "prior_year"}
_DATEADD = {"YEAR": "prior_year", "QUARTER": "prior_quarter", "MONTH": "prior_month"}
_REFUSED_PERIODS = {"PREVIOUSYEAR", "PREVIOUSQUARTER", "PREVIOUSMONTH", "PARALLELPERIOD",
                    "DATESYTD", "DATESQTD", "DATESMTD", "DATESBETWEEN", "DATESINPERIOD"}


@dataclass(frozen=True)
class Context:
    """How a base value's filters differ from the answer row's own."""

    removed: frozenset[str] = frozenset()  # columns whose filters are removed
    remove_all: bool = False  # ALL(), ALL(table), REMOVEFILTERS()
    conditions: tuple[Filter, ...] = ()  # filters added by CALCULATE
    variant: str | None = None  # time-intelligence variant measure kind
    variant_date: tuple[str, str] | None = None  # declared physical-column/UDA identity
    # Bug-12845: columns an iterator or RANKX adds to the row's grain (one
    # value per member), and ALLSELECTED: grouping removed, query filters kept.
    grouped: tuple[str, ...] = ()
    unselected: frozenset[str] = frozenset()
    unselect_all: bool = False


@dataclass(frozen=True)
class Base:
    """One governed value: a model measure, optionally with the client's own
    aggregation, or the client's aggregation of a model column (``measure``
    then names the column), in a context."""

    measure: str
    aggregation: str | None
    context: Context
    # A row expression over the model's columns, in SQL, for an iterator over
    # the model's rows (SUMX('T', 'T'[a] * 'T'[b])): aggregated as written.
    expression: str | None = None
    measure_result_type: str | None = None


@dataclass
class Measure:
    """A compiled measure expression."""

    compute: Compiled
    result_type: str
    bases: set[Base] = field(default_factory=set)
    model_measure: dict[str, Any] | None = None  # set when it is one model measure as is


def deref(node: Node, variables: dict[str, Node]) -> Node:
    """The expression a ``DEFINE VAR`` name stands for, followed through names."""
    seen = set()
    while node.kind == "ident" and node.name.upper() in variables:
        if node.name.upper() in seen:
            raise ValueError(f"DAX variable {node.name} refers to itself.")
        seen.add(node.name.upper())
        node = variables[node.name.upper()]
    return node


class Compiler:
    def __init__(
        self, names: Names, query_measures: dict[str, Node],
        variables: dict[str, Node] | None = None,
        column_type: Callable[[Node], str | None] | None = None,
    ) -> None:
        self.names = names
        self.query_measures = query_measures
        # The query's DEFINE VAR tables: Power BI's cross-highlight names its
        # filter as a variable, CALCULATE(m, KEEPFILTERS(__H0FilterTable)) (Bug-12839).
        self.variables = variables or {}
        self.column_type = column_type
        self._expanding: set[str] = set()

    def compile(self, node: Node, ctx: Context = Context()) -> Measure:
        bases: set[Base] = set()
        model: list[dict[str, Any]] = []
        compute = self._compile(node, ctx, {}, bases, model)
        kind = self._infer_type(node, ctx, {})
        # A report alias is a plain model measure only when its definition is
        # also a reference. Its expression otherwise owns its type and order.
        while node.kind == "column" and node.name.upper() in self.query_measures:
            node = self.query_measures[node.name.upper()]
        return Measure(compute, kind, bases, model[0] if len(model) == 1 and node.kind == "column" else None)

    def _result_type(self, node: Node, ctx: Context, scope: dict[str, tuple[Compiled, str]]) -> str:
        return self._infer_type(node, ctx, {name: kind for name, (_, kind) in scope.items()})

    def _infer_type(self, node: Node, ctx: Context, scope: dict[str, str]) -> str:
        """Infer the result in the same filter context used to compile its values."""
        def of(child):
            return self._infer_type(child, ctx, scope)

        if node.kind == "ident":
            return scope.get(node.name.upper(), "double")
        if node.kind == "string":
            return "string"
        if node.kind == "number":
            return "int64" if isinstance(node.value, int) else "double"
        if node.kind == "binary" and len(node.items) == 2:
            return binary_type(node.name, of(node.items[0]), of(node.items[1]))
        if node.kind == "unary":
            return "boolean" if node.name == "NOT" else of(node.items[0])
        if node.kind == "column":
            if node.name.upper() in self.query_measures:
                return self._infer_type(self.query_measures[node.name.upper()], ctx, {})
            measure = self.names.measure(node.name)
            if measure is not None:
                return tabular_measure_type(self._resolve_measure(measure, ctx))
            return self._column_type(node)
        if node.kind == "var_block":
            inner = dict(scope)
            for name, value in node.vars:
                inner[name] = self._infer_type(value, ctx, inner)
            return self._infer_type(node.items[0], ctx, inner)
        if node.kind == "call":
            return self._call_type(node, ctx, of, scope)
        return "double"

    def _call_type(self, node: Node, ctx: Context, of: Callable[[Node], str], scope: dict[str, str]) -> str:
        name, args = node.name, node.items
        if name in _AGGREGATIONS and len(args) == 1 and args[0].kind == "column":
            agg = _AGGREGATIONS[name]
            measure = self.names.measure(args[0].name)
            if measure is not None:
                return tabular_measure_type(self._resolve_measure(measure, ctx), agg)
            if name == "COUNT":
                return "int64"
            if name in ("MIN", "MAX"):
                return self._column_type(args[0])
        if name in _BOOLEAN_CALLS:
            return "boolean"
        if name in _INTEGER_CALLS:
            return "int64"
        if name == "BLANK" and not args:
            return "blank"
        if name in ("DATE", "DATETIME"):
            return "datetime"
        if name == "IF" and len(args) >= 2:
            return common_result_type([of(n) for n in args[1:3]])
        if name == "COALESCE" and args:
            return common_result_type([of(n) for n in args])
        if name == "SWITCH" and len(args) >= 3:
            results = list(args[2::2])
            if len(args) % 2 == 0:
                results.append(args[-1])
            return common_result_type([of(n) for n in results])
        if name == "SELECTEDVALUE" and args:
            return self._column_type(args[0])
        if name == "CALCULATE" or name in _TOTALS:
            return self._infer_type(args[0], self._calculate_context(node, ctx), scope)
        if name in ("MINX", "MAXX") and len(args) == 2:
            return of(args[1])
        if name == "SUMX" and len(args) == 2 and of(args[1]) == "currency":
            return "currency"
        return "double"

    def _column_type(self, node: Node) -> str:
        return (self.column_type(node) if self.column_type else None) or "double"

    def _calculate_context(self, node: Node, ctx: Context) -> Context:
        if node.name == "CALCULATE":
            return self.modify(ctx, node.items[1:])
        if len(node.items) != 2:
            raise ValueError(
                f"DAX {node.name}() is answered from the model's period measure with a "
                "measure and a date column only; a filter or year-end argument is not."
            )
        date = self._date_column(node.name, node.items[1])
        return replace(ctx, variant=_TOTALS[node.name], variant_date=date)

    # Each _compile returns a function of the row's base-value getter.
    def _compile(self, node, ctx, scope, bases, model) -> Compiled:
        kind = node.kind
        if kind == "number":
            value = node.value
            if isinstance(value, float):
                return _CompiledDecimal(value, decimal_literal(node))
            return lambda get, v=value: v
        if kind == "string":
            return lambda get, v=node.value: v
        if kind == "column":
            return self._reference(node, ctx, scope, bases, model)
        if kind == "ident":
            if node.name.upper() in scope:
                return scope[node.name.upper()][0]
            raise ValueError(f"Unknown DAX name '{node.name}'.")
        if kind == "var_block":
            inner = dict(scope)
            for name, value in node.vars:
                inner[name] = (self._compile(value, ctx, inner, bases, model), self._result_type(value, ctx, inner))
            return self._compile(node.items[0], ctx, inner, bases, model)
        if kind == "unary":
            operand = self._compile(node.items[0], ctx, scope, bases, model)
            if node.name == "NOT":
                return lambda get, f=operand: not _truth(f(get))
            if node.name == "-":
                if isinstance(operand, _CompiledDecimal):
                    return _CompiledDecimal(negate(operand.value), operand.exact.copy_negate())
                result_kind = self._result_type(node.items[0], ctx, scope)
                return lambda get: negate(operand(get), result_kind)
            return operand
        if kind == "binary":
            left, right = (self._compile(i, ctx, scope, bases, model) for i in node.items)
            operator = node.name
            if operator == "IN":
                raise ValueError("DAX IN is supported in filters only.")
            left_literal, right_literal = _exact_literal(left), _exact_literal(right)
            result_kind = self._result_type(node, ctx, scope)
            return lambda get: binary(
                operator, left(get), right(get), result_kind=result_kind,
                left_literal=left_literal, right_literal=right_literal,
            )
        if kind == "call":
            return self._call(node, ctx, scope, bases, model)
        raise ValueError(f"Unsupported DAX expression '{node.text[:80]}'.")

    def _reference(self, node, ctx, scope, bases, model) -> Compiled:
        self.names.table(node.table, allow_hierarchy=False)
        key = node.name.upper()
        if key in self.query_measures:
            if key in self._expanding:
                raise ValueError(f"DAX measure [{node.name}] refers to itself.")
            self._expanding.add(key)
            try:
                return self._compile(self.query_measures[key], ctx, {}, bases, model)
            finally:
                self._expanding.discard(key)
        measure = self.names.measure(node.name)
        if measure is None:
            raise ValueError(
                f"Unknown DAX measure reference '{node.name}'. A column can be "
                "used in a measure only inside an aggregation or a filter."
            )
        return self._base(measure, None, ctx, bases, model)

    def _resolve_measure(self, measure, ctx: Context):
        if ctx.variant:
            return self.names.variant(measure, ctx.variant, ctx.variant_date)
        return measure

    def _base(self, measure, aggregation, ctx, bases, model) -> Compiled:
        measure = self._resolve_measure(measure, ctx)
        if ctx.variant:
            ctx = replace(ctx, variant=None, variant_date=None)
        model.append(measure)
        base = Base(str(measure["name"]), aggregation, ctx,
                    measure_result_type=tabular_measure_type(measure, aggregation))
        bases.add(base)
        return lambda get, b=base: get(b)

    def _column_base(self, function: str, column: str, ctx: Context, bases: set) -> Compiled:
        """An aggregation of a model column (``MIN('T'[date])``, as a date
        slicer reads its range): one governed value over the persona's column.
        DISTINCTCOUNT is refused: DAX counts a blank as a value, SQL does not."""
        if function == "DISTINCTCOUNT":
            raise ValueError("DAX DISTINCTCOUNT() of a column is not answered by this server.")
        if ctx.variant:
            raise ValueError(f"DAX time functions need a model measure; '{column}' is a column.")
        base = Base(column, _AGGREGATIONS[function], ctx)
        bases.add(base)
        return lambda get, b=base: get(b)

    def _call(self, node, ctx, scope, bases, model) -> Compiled:
        name, args = node.name, node.items

        def arg(i):
            return self._compile(args[i], ctx, scope, bases, model)

        if name in ("BLANK", "TRUE", "FALSE") and not args:
            value = {"BLANK": None, "TRUE": True, "FALSE": False}[name]
            return lambda get, v=value: v
        if name == "DIVIDE" and len(args) in (2, 3):
            num, den = arg(0), arg(1)
            alt = self._branch(args[2], ctx, scope, bases, model, "double") if len(args) == 3 else (lambda get: None)
            return lambda get: divide(num(get), den(get), alt(get))
        if name == "IF" and len(args) in (2, 3):
            test = arg(0)
            then, *rest = self._branches(node, ctx, scope, bases, model, start=1)
            other = rest[0] if rest else (lambda get: None)
            return lambda get: then(get) if _truth(test(get)) else other(get)
        if name == "ISBLANK" and len(args) == 1:
            inner = arg(0)
            return lambda get: inner(get) is None
        if name == "COALESCE" and len(args) >= 2:
            parts = self._branches(node, ctx, scope, bases, model)
            return lambda get: next((v for v in (p(get) for p in parts) if v is not None), None)
        if name in ("AND", "OR") and len(args) == 2:
            left, right = arg(0), arg(1)
            op = "&&" if name == "AND" else "||"
            return lambda get: binary(op, left(get), right(get))
        if name == "NOT" and len(args) == 1:
            inner = arg(0)
            return lambda get: not _truth(inner(get))
        if name in _AGGREGATIONS and len(args) == 1 and args[0].kind == "column":
            self.names.table(args[0].table)
            measure = self.names.measure(args[0].name)
            if measure is None:
                return self._column_base(name, self.names.column(args[0]), ctx, bases)
            self.names.table(args[0].table, allow_hierarchy=False)
            return self._base(measure, _AGGREGATIONS[name], ctx, bases, model)
        if (name == "CALCULATE" or name in _TOTALS) and args:
            return self._compile(args[0], self._calculate_context(node, ctx), scope, bases, model)
        compiled = _functions.compile_call(self, node, ctx, scope, bases, model)
        if compiled is not None:
            return compiled
        raise ValueError(f"Unsupported DAX function {name}() in a measure expression.")

    def _branch(self, node, ctx, scope, bases, model, result_kind) -> Compiled:
        part = self._compile(node, ctx, scope, bases, model)
        return self._promote_branch(part, node, ctx, scope, result_kind)

    def _branches(self, node, ctx, scope, bases, model, *, start=0) -> list[Compiled]:
        nodes = node.items[start:]
        parts = [self._compile(n, ctx, scope, bases, model) for n in nodes]
        result_kind = self._result_type(node, ctx, scope)
        return [self._promote_branch(part, n, ctx, scope, result_kind) for part, n in zip(parts, nodes)]

    def _promote_branch(self, part, node, ctx, scope, result_kind) -> Compiled:
        source_kind = self._result_type(node, ctx, scope)
        if numeric_promotion_needed(source_kind, result_kind):
            return lambda get: promote_numeric(part(get), result_kind)
        return part

    def modify(self, ctx: Context, modifiers: tuple[Node, ...]) -> Context:
        """The context CALCULATE's filter arguments make from *ctx*."""
        removed, remove_all = set(ctx.removed), ctx.remove_all
        conditions, variant = list(ctx.conditions), ctx.variant
        variant_date = ctx.variant_date
        unselected, unselect_all = set(ctx.unselected), ctx.unselect_all
        overrides: list[Filter] = []
        keeps: list[Filter] = []
        # The columns this call's own arguments filter, and whether one of
        # them filters a whole table: they replace an iterator's member.
        named: set[str] = set()
        whole = False
        for mod in modifiers:
            mod = deref(mod, self.variables)
            if mod.kind == "call" and mod.name == "ALLSELECTED":
                # The visual's selection: the row's grouping on these columns
                # is removed, the query's filter tables stay (Bug-12845).
                if not mod.items or all(i.kind in ("table", "ident") for i in mod.items):
                    for item in mod.items:
                        self.names.table(item.name, allow_hierarchy=False)
                    unselect_all = whole = True
                else:
                    columns = {self.names.column(i) for i in mod.items}
                    unselected |= columns
                    named |= columns
                continue
            if mod.kind == "call" and mod.name in ("ALL", "REMOVEFILTERS"):
                if not mod.items or all(i.kind in ("table", "ident") for i in mod.items):
                    for item in mod.items:
                        self.names.table(item.name, allow_hierarchy=False)
                    remove_all, conditions, whole = True, [], True
                    continue
                columns = {self.names.column(i) for i in mod.items}
                removed |= columns
                named |= columns
                conditions = [c for c in conditions if not c.columns & columns]
                continue
            if mod.kind == "call" and mod.name in _PERIODS and len(mod.items) == 1:
                variant_date = self._date_column(mod.name, mod.items[0])
                variant = _PERIODS[mod.name]
                continue
            if mod.kind == "call" and mod.name == "DATEADD":
                variant, variant_date = self._dateadd(mod)
                continue
            if mod.kind == "call" and (mod.name in _REFUSED_PERIODS or mod.name in _PERIODS):
                raise ValueError(
                    f"DAX {mod.name}() is not answered by this server: no period measure of "
                    "the model holds its meaning."
                )
            if mod.kind == "call" and mod.name == "KEEPFILTERS" and len(mod.items) == 1:
                keeps.append(self._filter(deref(mod.items[0], self.variables)))
                continue
            if mod.kind == "call" and mod.name == "FILTER" and len(mod.items) == 2:
                table, predicate = mod.items[0], condition(mod.items[1], self.names)
                if table.kind == "call" and table.name in ("ALL", "REMOVEFILTERS") and (
                        not table.items or all(i.kind in ("table", "ident") for i in table.items)):
                    for item in table.items:
                        self.names.table(item.name, allow_hierarchy=False)
                    # FILTER(ALL('T'), cond): the outer filters are removed, then
                    # cond applies (review A-4).
                    remove_all, conditions, whole = True, [], True
                    overrides.append(predicate)
                elif table.kind == "call" and table.name == "ALL" and table.items \
                        and all(i.kind == "column" for i in table.items):
                    columns = {self.names.column(i) for i in table.items}
                    removed |= columns
                    conditions = [c for c in conditions if not c.columns & columns]
                    overrides.append(predicate)
                else:
                    column_table(table, self.names)  # refuses a table it cannot read
                    keeps.append(predicate)
                continue
            overrides.append(self._filter(mod))
        for flt in overrides:
            removed |= flt.columns
            named |= flt.columns
            conditions = [c for c in conditions if not c.columns & flt.columns]
        # An iterator's or RANKX's member (grouped) is a filter like any other:
        # ALL, ALLSELECTED or a new filter on its column replaces it, whatever
        # the outer context already removed (PBI-R1-F02); KEEPFILTERS does not.
        grouped = () if whole else tuple(c for c in ctx.grouped if c not in named)
        return replace(
            ctx, removed=frozenset(removed), remove_all=remove_all,
            conditions=tuple(conditions + overrides + keeps), variant=variant, variant_date=variant_date,
            unselected=frozenset(unselected), unselect_all=unselect_all, grouped=grouped,
        )

    def _date_column(self, function: str, node: Node) -> tuple[str, str]:
        """The date argument of a time function must be a date column."""
        column = self.names.column(node) if node.kind == "column" else None
        if column not in self.names.date_columns:
            raise ValueError(f"DAX {function}() needs a date column of the model as its dates.")
        identity = self.names.column_identities.get(column)
        if identity is None:
            raise ValueError(f"DAX {function}() requires a declared identity for the requested date.")
        return identity

    def _dateadd(self, node: Node) -> tuple[str, tuple[str, str]]:
        """``DATEADD(dates, -1, YEAR|QUARTER|MONTH)``: the model's prior period."""
        args = node.items
        if len(args) != 3:
            raise ValueError("DAX DATEADD() needs dates, a number of intervals and an interval.")
        date = self._date_column("DATEADD", args[0])
        offset, interval = args[1], args[2]
        step = -float(offset.items[0].value) if (
            offset.kind == "unary" and offset.name == "-" and offset.items[0].kind == "number"
        ) else (float(offset.value) if offset.kind == "number" else None)
        unit = (interval.name if interval.kind in ("ident", "table", "direction") else "").upper()
        if step != -1 or unit not in _DATEADD:
            raise ValueError(
                f"DAX DATEADD() is answered for one period back (-1 YEAR, QUARTER or MONTH); "
                f"'{node.text[:60]}' is not."
            )
        return _DATEADD[unit], date

    def _filter(self, node: Node) -> Filter:
        if node.kind == "call" and node.name == "TREATAS":
            return treatas(node, self.names)
        return condition(node, self.names)


_BOOLEAN_CALLS = {"TRUE", "FALSE", "ISBLANK", "AND", "OR", "NOT",
                  "ISINSCOPE", "ISFILTERED", "HASONEVALUE"}
_INTEGER_CALLS = {"RANKX", "COUNTX"}


def common_result_type(types: list[str]) -> str:
    """The type of a result that is one of *types* (blank branches left out):
    the common numeric type when the alternatives have different numeric types."""
    known = [t for t in types if t != "blank"]
    if not known:
        return "blank"
    kinds = set(known)
    if len(kinds) == 1:
        return known[0]
    if kinds == {"int64", "currency"}:
        return "currency"
    return "double"


def numeric_promotion_needed(source: str, target: str) -> bool:
    return (source, target) in {("currency", "double"), ("int64", "double"), ("int64", "currency")}


def promote_numeric(value, target: str):
    """*value* in the common numeric type *target*. An exact dimension member
    keeps its identity; in a Currency result it must still fit Currency."""
    if value is None:
        return value
    if isinstance(value, ExactIntegerMember):
        if target == "currency":
            currency_value(value)
        return value
    return currency_value(value) if target == "currency" else float(value)


# ---------------------------------------------------------------------------
# DAX arithmetic (blank rules of the Analysis Services engine)
# ---------------------------------------------------------------------------

class DaxDate(str):
    """A Date/DateTime value: its ISO text, typed by the column's declaration
    (never by its look), so a comparison sees a date (Bug-13194). It reads,
    groups, sorts and serialises as that text; as a number it is the DAX day
    serial (days since 1899-12-30, the time as a fraction)."""

    @staticmethod
    def clock_datetime(value: str) -> datetime | None:
        """Represent an ISO time as a fraction of the tabular epoch day."""
        value = value.strip()
        if value[2:3] != ":":
            return None
        try:
            clock = time.fromisoformat(value)
        except ValueError:
            return None
        return datetime.combine(_DAY_ZERO.date(), clock.replace(tzinfo=None))

    def serial(self) -> float:
        moment = self.clock_datetime(self)
        if moment is None:
            try:
                moment = datetime.fromisoformat(self.strip().replace(" ", "T"))
            except ValueError:
                raise ValueError(f"A DAX date value '{self}' is not an ISO date.") from None
        return (moment.replace(tzinfo=None) - _DAY_ZERO).total_seconds() / 86400


    @classmethod
    def from_serial(cls, serial: float) -> "DaxDate":
        return cls((_DAY_ZERO + timedelta(days=serial)).isoformat(timespec="seconds"))


_DAY_ZERO = datetime(1899, 12, 30)


def binary_type(op: str, left: str, right: str) -> str:
    """The tabular type of ``left <op> right`` ("blank" for BLANK). A date
    plus anything, and a date minus anything, is a Date/time (Power BI data
    types, implicit conversion tables for Addition and Subtraction)."""
    if op in ("=", "==", "<>", "<", ">", "<=", ">=", "&&", "||", "IN"):
        return "boolean"
    if op == "&":
        return "string"
    if (op == "+" and "datetime" in (left, right)) or (op == "-" and left == "datetime"):
        return "datetime"
    if left == "blank":
        left = "int64"
    if right == "blank":
        right = "int64"
    kinds = {left, right}
    if "currency" in kinds and kinds <= {"int64", "currency", "double"}:
        if op in ("+", "-") and "double" not in kinds:
            return "currency"
        if op == "*" and left != right:
            return "currency"
        if op == "/" and left == "currency" and right != "currency":
            return "currency"
    if op in ("+", "-", "*") and left == right == "int64":
        return "int64"
    return "double"


def _number(value):
    if isinstance(value, DaxDate):
        return value.serial()
    return value if isinstance(value, int) else float(value)


def negate(value, result_kind: str | None = None):
    """Apply DAX unary arithmetic without changing the numeric type."""
    if result_kind == "currency" and isinstance(value, Decimal):
        return value.copy_negate()
    return None if value is None else -_number(value)


def _comparison_number(value, literal: Decimal | None = None, *, exact: bool = False) -> int | Decimal:
    # Preserve a literal's spelling when it is compared with an exact member.
    if exact and literal is not None:
        return literal
    if value is None:
        return 0
    number = value if isinstance(value, Decimal) else _number(value)
    if isinstance(number, float):
        # A whole Double can have a shorter decimal spelling than its actual
        # integer value. Use that integer so equality and ordering agree with Int64.
        return int(number) if number.is_integer() else Decimal(str(number))
    return number


def numeric_order_key(value, literal: Decimal | None = None, *, exact: bool = False) -> tuple[bool, int | Decimal]:
    """Use the scalar comparison values for ordering, with NaN last."""
    number = _comparison_number(value, literal, exact=exact)
    if isinstance(number, Decimal) and number.is_nan():
        return True, 0
    return False, number


def aggregate_values(function: str, values: list, result_type: str | None = None) -> Any:
    """DAX iterator aggregation, shared by member and CURRENTGROUP iterators."""
    present = [v for v in values if v is not None and not isinstance(v, bool)]
    if function == "COUNTX":
        return len(present) or None
    if not present:
        return None
    numbers = [v for v in present if isinstance(v, (int, float, Decimal))]
    if function in ("MINX", "MAXX"):
        # Mixed-type extrema consider numbers; text-only extrema keep text.
        candidates = numbers or present
        if function == "MINX":
            return min(candidates, key=lambda v: (v.casefold() if isinstance(v, str) else v,
                                                  -exact_member_priority(v)))
        return max(candidates, key=lambda v: (v.casefold() if isinstance(v, str) else v,
                                              exact_member_priority(v)))
    if not numbers:
        return None
    if function == "SUMX" and result_type == "currency":
        # Currency operands have at most 19 digits. Allow room for the sum
        # before the wire encoder checks the fixed-point range.
        with localcontext() as context:
            context.prec = max(context.prec, 19 + len(str(len(numbers))))
            return sum(numbers, Decimal(0))
    total = sum(_number(v) for v in numbers)
    return total if function == "SUMX" else total / len(numbers)


def _truth(value) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value)
    return bool(_number(value))


def divide(numerator, denominator, alternate=None):
    if numerator is None:
        return None
    if denominator is None or _number(denominator) == 0:
        return alternate
    return _number(numerator) / _number(denominator)


_ARITHMETIC = {"+": operator.add, "-": operator.sub, "*": operator.mul, "/": operator.truediv}


def _currency_binary(op: str, a, b) -> Decimal | None:
    if (a is None and (b is None or op in ("*", "/"))) or (op == "*" and b is None):
        return None
    x, y = (Decimal(str(value)) if value is not None else Decimal(0) for value in (a, b))
    if not x.is_finite() or not y.is_finite() or (op == "/" and not y):
        raise ValueError("DAX Currency arithmetic requires finite operands and a nonzero divisor.")
    # The widest fixed-point product has two 19-digit operands. Round once,
    # after the operation, and validate the resulting Currency range.
    with localcontext() as context:
        context.prec = 40
        result = _ARITHMETIC[op](x, y)
    return currency_value(result, rounding=ROUND_HALF_UP)


def binary(op: str, a, b, *, result_kind: str | None = None,
           left_literal: Decimal | None = None, right_literal: Decimal | None = None):
    if op in ("&&", "||"):
        return (_truth(a) and _truth(b)) if op == "&&" else (_truth(a) or _truth(b))
    if op == "&":
        return ("" if a is None else _text(a)) + ("" if b is None else _text(b))
    if op in ("=", "==", "<>", "<", ">", "<=", ">="):
        return _compare(op, a, b, left_literal=left_literal, right_literal=right_literal)
    if result_kind == "currency":
        return _currency_binary(op, a, b)
    if op in ("+", "-"):
        if a is None and b is None:
            return None
        x, y = (0 if a is None else _number(a)), (0 if b is None else _number(b))
        result = x + y if op == "+" else x - y
        if isinstance(a, DaxDate) or (op == "+" and isinstance(b, DaxDate)):
            return DaxDate.from_serial(result)
        return result
    if op in ("*", "^"):
        if a is None or b is None:
            return None
        return _number(a) * _number(b) if op == "*" else _number(a) ** _number(b)
    if op == "/":
        if a is None:
            return None
        x = _number(a)
        y = 0.0 if b is None else _number(b)
        if y == 0:
            return math.nan if x == 0 else math.copysign(math.inf, x)
        return x / y
    raise ValueError(f"Unsupported DAX operator '{op}'.")


def _text(value) -> str:
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


# DAX compares numeric with numeric (Integer, Number, Currency, Date/time),
# Boolean with Boolean and Text with Text; BLANK beside any type. Any other
# pair is an error ("DAX operators", Compatibility,
# https://learn.microsoft.com/dax/dax-operator-reference#compatibility).
_DAX_TYPE_NAMES = {"string": "Text", "boolean": "True/False", "int64": "Integer",
                   "double": "Number", "currency": "Currency", "datetime": "Date"}
_COMPARISON_CLASS = {"string": "text", "boolean": "boolean", "int64": "number",
                     "double": "number", "currency": "number", "datetime": "number"}


def check_comparable(left: str | None, right: str | None) -> None:
    """Refuse a comparison of two tabular types DAX does not compare
    (Bug-13193). ``None`` is BLANK or an unknown type: never refused."""
    if left is None or right is None:
        return
    if _COMPARISON_CLASS.get(left, left) != _COMPARISON_CLASS.get(right, right):
        raise ValueError(
            "DAX comparison operations do not support comparing values of type "
            f"{_DAX_TYPE_NAMES.get(left, left)} with values of type {_DAX_TYPE_NAMES.get(right, right)}."
        )


def _value_type(value) -> str | None:
    """The tabular type of an evaluated value; values are typed by their
    declaration before they reach the gateway's expressions."""
    if value is None:
        return None
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "int64"
    if isinstance(value, DaxDate):
        return "datetime"
    if isinstance(value, bytes):
        return "binary"
    if isinstance(value, str):
        return "string"
    return "double"


def _compare(op: str, a, b, *, left_literal: Decimal | None = None, right_literal: Decimal | None = None) -> bool:
    if op == "==":
        if (a is None) != (b is None):
            return False
        op = "="
    check_comparable(_value_type(a), _value_type(b))
    if isinstance(a, DaxDate) or isinstance(b, DaxDate):
        x = 0 if a is None else _number(a)
        y = 0 if b is None else _number(b)
    elif isinstance(a, str) or isinstance(b, str):
        x = "" if a is None else _text(a).casefold()
        y = "" if b is None else _text(b).casefold()
    elif isinstance(a, bytes) or isinstance(b, bytes):
        if a is None or b is None:
            if op in ("=", "<>"):
                return op == "<>"
            raise ValueError("A DAX comparison with BLANK() must be = or <>.")
        x, y = a, b
    else:
        x = _comparison_number(a, left_literal, exact=isinstance(b, Decimal))
        y = _comparison_number(b, right_literal, exact=isinstance(a, Decimal))
        if (isinstance(x, Decimal) and x.is_nan()) or (isinstance(y, Decimal) and y.is_nan()):
            return op == "<>"
    return {"=": x == y, "<>": x != y, "<": x < y, ">": x > y, "<=": x <= y, ">=": x >= y}[op]


from . import dax_measure_functions as _functions  # noqa: E402  (uses Base, Context)
