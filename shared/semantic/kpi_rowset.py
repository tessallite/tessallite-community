"""Evaluate one statement over an already-governed KPI scorecard rowset.

The query router and the gateway's live-persona fallback share this owner.
Only the supplied KPI rows enter its private in-memory relation; no source
or model metadata is read and no KPI formula is evaluated here. An unsupported
statement refuses rather than returning the unfiltered scorecard.

Exact numeric KPI columns are held as decimal text; their numeric operations,
comparisons and ordering run on ``Decimal`` values. An explicitly requested
floating-point type uses the private relation's native approximate arithmetic.
Exact arithmetic stays within
PostgreSQL's NUMERIC limits and raises PostgreSQL's error beyond them; division
rounds to the scale PostgreSQL chooses. ``evaluated_at`` orders, groups and
compares as a UTC instant while keeping the text it arrived with. Each
statement runs under a work budget (``KPI_STATEMENT_MAX_STEPS``), a per-value
size limit (``KPI_STATEMENT_MAX_VALUE_BYTES``) and the system result row and
byte caps.
"""
from __future__ import annotations

import operator
import re
import sqlite3
import struct
from collections import deque
from collections.abc import Callable
from contextlib import closing
from datetime import datetime, timezone
from decimal import (
    ROUND_HALF_UP, Decimal, DecimalException, InvalidOperation,
)

import sqlglot
from sqlglot import exp

from shared.semantic.pg_numeric import (
    NUMERIC_CONTEXT as _DEC_CONTEXT,
    NUMERIC_FAILURE as _NUMERIC_FAILURE,
    NUMERIC_OPERATIONS as _DEC_SCALARS,
    PG_DIVISION_BY_ZERO as _PG_DIVISION_BY_ZERO,
    PG_OVERFLOW as _PG_OVERFLOW,
    NumericError,
    calculate_numeric,
    numeric_checked as _pg_numeric,
    numeric_divide as _dec_divide,
    numeric_error as _numeric_error,
    numeric_error_sqlstate,
    numeric_nonzero_divisor as _nonzero_divisor,
    numeric_scalar as _dec_scalar,
    numeric_text,
    numeric_to_decimal as _to_decimal,
)

_TABLE = "kpis"
# Timestamp comparisons run on UTC instants, not on offset-bearing text.
_UTC_FN = "tessallite_kpi_utc"
# Numeric KPI columns order as exact decimals and evaluated_at as UTC instants.
_DECIMAL_COLLATION = "tessallite_kpi_decimal"
_FLOAT_COLLATION = "tessallite_kpi_float"
_INSTANT_COLLATION = "tessallite_kpi_instant"
_DEC_PREFIX = "tessallite_kpi_dec_"
# How many SQLite VM instructions run between two budget checks.
_PROGRESS_INTERVAL = 1000

_KPI_COLUMN_TYPES: dict[str, str] = {
    "kpi_name": "text",
    "value": "numeric",
    "target": "numeric",
    "status": "int4",
    "status_label": "text",
    "trend_pct": "numeric",
    "formatted_value": "text",
    "evaluated_at": "timestamp",
}

# SQLite column type and collation per KPI column kind.
_SQLITE_TYPE_BY_KIND: dict[str, tuple[str, str | None]] = {
    "numeric": ("TEXT", _DECIMAL_COLLATION),
    "int2": ("INTEGER", None),
    "int4": ("INTEGER", None),
    "int8": ("INTEGER", None),
    "float4": ("REAL", None),
    "float8": ("REAL", None),
    "boolean": ("INTEGER", None),
    "text": ("TEXT", None),
    "timestamp": ("TEXT", _INSTANT_COLLATION),
}

_DATE_TYPES = frozenset({exp.DataType.Type.DATE})
# A literal cast to a type without a zone keeps its wall clock, as PostgreSQL does.
_NAIVE_TIMESTAMP_TYPES = frozenset({
    exp.DataType.Type.TIMESTAMP, exp.DataType.Type.DATETIME,
    exp.DataType.Type.DATETIME2, exp.DataType.Type.TIMESTAMPNTZ,
})
_ZONED_TIMESTAMP_TYPES = frozenset({
    exp.DataType.Type.TIMESTAMPTZ, exp.DataType.Type.TIMESTAMPLTZ,
})
_VALUE_WINDOWS = (exp.Lag, exp.Lead, exp.FirstValue, exp.LastValue, exp.NthValue)
_NUMBER_KINDS = frozenset({"numeric", "int2", "int4", "int8", "float4", "float8"})

_PG_NUMERIC_LITERAL_RE = re.compile(
    r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$"
)
_PG_INT_LITERAL_RE = re.compile(r"^[+-]?\d+$")


def _canonical_kpi_col_kind(col_meta: object, col_name: str) -> str:
    raw_type = ""
    if isinstance(col_meta, dict):
        raw_type = str(col_meta.get("data_type") or col_meta.get("type") or "").strip().lower()
    if not raw_type:
        raw_type = _KPI_COLUMN_TYPES.get(col_name.lower(), "text")
    if raw_type in ("bool", "boolean"):
        return "boolean"
    if raw_type in ("int8", "bigint"):
        return "int8"
    if raw_type in ("int2", "smallint"):
        return "int2"
    if raw_type in ("int", "int4", "integer"):
        return "int4"
    if raw_type in ("real", "float4"):
        return "float4"
    if raw_type in ("float", "float8", "double", "double precision"):
        return "float8"
    if raw_type in ("numeric", "decimal", "number"):
        return "numeric"
    if raw_type in (
        "timestamp", "timestamptz", "timestamp with time zone",
        "timestamp without time zone", "date", "datetime",
    ):
        return "timestamp"
    return "text"


def _parse_pg_numeric_literal(raw: str) -> str | None:
    stripped = raw.strip()
    if not _PG_NUMERIC_LITERAL_RE.match(stripped):
        return None
    try:
        val = Decimal(stripped)
    except InvalidOperation:
        return None
    if not val.is_finite():
        return None
    return str(val)


def _utc_instant_text(raw: object) -> str | None:
    """Fixed-width UTC text for one timestamp; offset-free values are UTC."""
    if raw is None:
        return None
    if isinstance(raw, datetime):
        val = raw
    else:
        try:
            val = datetime.fromisoformat(str(raw).strip())
        except ValueError:
            return None
    if val.tzinfo is not None:
        val = val.astimezone(timezone.utc).replace(tzinfo=None)
    return val.isoformat(sep=" ", timespec="microseconds")


def _decimal_text(val: Decimal | None) -> str | None:
    return None if val is None else numeric_text(val)


def _stored_decimal(raw: object) -> object:
    try:
        return _decimal_text(_to_decimal(raw))
    except InvalidOperation:
        return raw


def _ordering(key):
    def compare(left: str, right: str) -> int:
        lk, rk = key(left), key(right)
        return (lk > rk) - (lk < rk)
    return compare


def _decimal_key(text: str) -> tuple:
    try:
        val = Decimal(text)
    except InvalidOperation:
        return (1, text)
    return (0, val) if val.is_finite() else (1, text)


def _instant_key(text: str) -> tuple:
    instant = _utc_instant_text(text)
    return (0, instant) if instant is not None else (1, text)


def _dec_cmp(left: object, right: object) -> int | None:
    lv, rv = _to_decimal(left), _to_decimal(right)
    if lv is None or rv is None:
        return None
    return (lv > rv) - (lv < rv)


def _dec_same(left: object, right: object) -> int:
    lv, rv = _to_decimal(left), _to_decimal(right)
    if lv is None or rv is None:
        return int(lv is None and rv is None)
    return int(lv == rv)


def _dec_extreme(pick, ignore_nulls: bool, *args: object) -> str | None:
    # Keep SQLGlot's authored policy: PostgreSQL ignores NULL, BigQuery does not.
    if not ignore_nulls and any(a is None for a in args):
        return None
    values = [_to_decimal(a) for a in args if a is not None]
    return _decimal_text(pick(values)) if values else None


class _DecSum:
    """Exact SUM, usable as an aggregate and as a window function."""

    def __init__(self) -> None:
        self.total = Decimal(0)
        self.count = 0

    def _add(self, raw: object, sign: int) -> None:
        val = _to_decimal(raw)
        if val is None:
            return
        try:
            step = _DEC_CONTEXT.add if sign > 0 else _DEC_CONTEXT.subtract
            self.total = _pg_numeric(step(self.total, val))
        except DecimalException as exc:
            raise _numeric_error(_PG_OVERFLOW) from exc
        self.count += sign

    def step(self, raw: object) -> None:
        self._add(raw, 1)

    def inverse(self, raw: object) -> None:
        self._add(raw, -1)

    def value(self) -> str | None:
        return _decimal_text(self.total) if self.count else None

    def finalize(self) -> str | None:
        return self.value()


class _DecAvg(_DecSum):
    def value(self) -> str | None:
        if not self.count:
            return None
        return _decimal_text(_dec_divide(self.total, Decimal(self.count)))


class _Float4Sum:
    """PostgreSQL REAL SUM with a float4 transition value."""

    def __init__(self, charge_work) -> None:
        self.total: float | None = None
        self.values: deque[float] = deque()
        self.charge_work = charge_work
        self.needs_rebuild = False

    def step(self, raw: object) -> None:
        if raw is None:
            return
        value = float(raw)
        self.values.append(value)
        if not self.needs_rebuild:
            self.total = value if self.total is None else _pg_float4_operation("add", self.total, value)

    def inverse(self, raw: object) -> None:
        if raw is None:
            return
        self.values.popleft()
        self.needs_rebuild = True

    def value(self) -> float | None:
        if self.needs_rebuild:
            # SQLite can evict several rows before adding the next ones. Only
            # the completed frame may be summed; a temporary suffix can overflow.
            self.charge_work(len(self.values))
            self.total = None
            for value in self.values:
                self.total = value if self.total is None else _pg_float4_operation("add", self.total, value)
            self.needs_rebuild = False
        return self.total

    def finalize(self) -> float | None:
        return self.value()


class _Float4Avg:
    """PostgreSQL REAL AVG result, accumulated and returned as float8."""

    def __init__(self, charge_work) -> None:
        self.total = 0.0
        self.count = 0
        self.values: deque[float] = deque()
        self.charge_work = charge_work
        self.needs_rebuild = False

    def step(self, raw: object) -> None:
        if raw is not None:
            value = float(raw)
            self.values.append(value)
            if not self.needs_rebuild:
                self.total += value
            self.count += 1

    def inverse(self, raw: object) -> None:
        if raw is not None:
            self.values.popleft()
            self.needs_rebuild = True
            self.count -= 1

    def value(self) -> float | None:
        if self.needs_rebuild:
            self.charge_work(len(self.values))
            self.total = 0.0
            for value in self.values:
                self.total += value
            self.needs_rebuild = False
        return self.total / self.count if self.count else None

    def finalize(self) -> float | None:
        return self.value()


def calculate_kpi_decimal(operation: str, *values: Decimal | int | float) -> Decimal:
    """Use the SQL rowset's exact NUMERIC arithmetic for KPI scalar fallback.

    This keeps Python's ambient Decimal context out of governed calculations,
    including PostgreSQL's explicit division and rounding rules.
    """
    return calculate_numeric(operation, *values)


_DEC_OP_BY_NODE = {
    exp.Add: "add", exp.Sub: "sub", exp.Mul: "mul", exp.Div: "div", exp.Mod: "mod",
    exp.Neg: "neg", exp.Abs: "abs",
}


def _parse_pg_int_literal(raw: str, kind: str = "int4") -> str | None:
    stripped = raw.strip()
    if not _PG_INT_LITERAL_RE.match(stripped):
        return None
    try:
        val = int(stripped)
    except ValueError:
        return None
    lower, upper = {
        "int2": (-32768, 32767), "int4": (-2147483648, 2147483647),
        "int8": (-9223372036854775808, 9223372036854775807),
    }[kind]
    if not (lower <= val <= upper):
        return None
    return str(val)


def _parse_kpi_statements(sql: str, input_dialect: str) -> list[exp.Expression]:
    """Preserve authored FLOAT width and PostgreSQL set-operation grouping."""
    from sqlglot.tokens import TokenType

    dialect = sqlglot.Dialect.get_or_raise(input_dialect)
    tokens = dialect.tokenize(sql)
    if input_dialect in {"bigquery", "tsql"}:
        for token in tokens:
            if token.token_type == TokenType.FLOAT and token.text.upper() == "FLOAT":
                token.token_type = TokenType.DOUBLE
    statements = []
    for tree in dialect.parser().parse(tokens, sql):
        if tree is None:
            continue
        # SQLGlot groups all set operators left-to-right. INTERSECT binds
        # tighter; explicit subqueries remain atomic. Reuse the original nodes
        # so ALL/DISTINCT and branch boundaries survive the rotation.
        for node in reversed(list(tree.walk(bfs=False))):
            if not isinstance(node, exp.Intersect) or not isinstance(node.this, (exp.Union, exp.Except)):
                continue
            lower = node.this
            right = lower.expression
            if node is tree:
                tree = lower
            else:
                node.replace(lower)
            node.set("this", right)
            lower.set("expression", node)
            if lower is tree:
                lower.parent = None
            for modifier in ("order", "limit", "offset"):
                if node.args.get(modifier) is not None:
                    lower.set(modifier, node.args[modifier])
                    node.set(modifier, None)
        statements.append(tree)
    return statements


def _cast_target_kind(dtype: exp.Expression | None) -> str | None:
    if dtype is None:
        return None
    if isinstance(dtype, exp.DataType) and dtype.this in {exp.DataType.Type.FLOAT, exp.DataType.Type.DOUBLE}:
        if dtype.expressions:
            try:
                bits = int(dtype.expressions[0].this.this)
            except (AttributeError, TypeError, ValueError):
                return None
            return ("float4" if bits <= 24 else "float8") if 1 <= bits <= 53 else None
        return "float4" if dtype.this == exp.DataType.Type.FLOAT else "float8"
    token = dtype.sql(dialect="postgres").strip().lower().split("(")[0].strip()
    if token in ("int2", "smallint"):
        return "int2"
    if token in ("int", "int4", "integer"):
        return "int4"
    if token in ("int8", "bigint"):
        return "int8"
    if token in ("numeric", "decimal"):
        return "numeric"
    if token in ("text", "varchar", "char", "character", "character varying", "string"):
        return "text"
    if token in ("date", "timestamp", "timestamptz", "datetime"):
        return "timestamp"
    return None


def _unwrap_expr(node: exp.Expression) -> exp.Expression:
    while isinstance(node, (exp.Paren, exp.Alias)):
        node = node.this
    return node


def _is_number_literal(node: exp.Expression) -> bool:
    unwrapped = _unwrap_expr(node)
    if isinstance(unwrapped, exp.Literal) and unwrapped.is_number:
        return True
    if (
        isinstance(unwrapped, exp.Neg)
        and isinstance(unwrapped.this, exp.Literal)
        and unwrapped.this.is_number
    ):
        return True
    return False


def _select_sources(select: exp.Select) -> list[exp.Expression]:
    sources = [select.args["from_"].this] if select.args.get("from_") else []
    return sources + [join.this for join in select.args.get("joins") or []]


def _source_targets(
    source: exp.Expression, col_kinds: dict[str, str],
) -> list[tuple[str, list]] | None:
    """``(name, targets)`` for each column one FROM or JOIN source provides.

    A target is a base KPI column name or the projection that computes the
    column; a set operation's column has one projection per branch.
    """
    if isinstance(source, exp.Table):
        columns = [(name, [name]) for name in col_kinds]
    elif isinstance(source, exp.Subquery) and isinstance(source.this, exp.Query):
        columns = _output_targets(source.this, col_kinds)
        if columns is None:
            return None
    else:
        return None
    alias = source.args.get("alias")
    renamed = [c.name.lower() for c in alias.columns] if alias is not None else []
    return [
        (renamed[i] if i < len(renamed) else name, targets)
        for i, (name, targets) in enumerate(columns)
    ]


def _output_targets(
    query: exp.Query, col_kinds: dict[str, str],
) -> list[tuple[str, list]] | None:
    """``(name, targets)`` for each output column of *query*; None if unknown.

    Parenthesized derived queries are transparent for output type inference.
    Keep this traversal aligned with relation rewriting, which accepts nested
    Subquery wrappers around a Select or set operation.
    """
    while isinstance(query, exp.Subquery) and isinstance(query.this, exp.Query):
        query = query.this
    if isinstance(query, exp.SetOperation):
        left = _output_targets(query.left, col_kinds)
        right = _output_targets(query.right, col_kinds)
        if left is None or right is None or len(left) != len(right):
            return None
        return [(name, a + b) for (name, a), (_, b) in zip(left, right)]
    if not isinstance(query, exp.Select):
        return None
    columns: list[tuple[str, list]] = []
    for proj in query.expressions:
        if not _is_star(proj):
            columns.append((proj.alias_or_name.lower(), [proj]))
            continue
        qualifier = proj.table.lower() if isinstance(proj, exp.Column) else ""
        for source in _select_sources(query):
            if qualifier and source.alias_or_name.lower() != qualifier:
                continue
            provided = _source_targets(source, col_kinds)
            if provided is None:
                return None
            columns.extend(provided)
    return columns


def _within(node: exp.Expression, container: exp.Expression) -> bool:
    while node is not None:
        if node is container:
            return True
        node = node.parent
    return False


def _resolve_column(
    column: exp.Column, col_kinds: dict[str, str], *, local_source_only: bool = False,
) -> list | None:
    """The targets *column* reads, or None when it cannot be resolved.

    The column is resolved the way SQLite, which runs the statement, resolves
    it: through its own SELECT's sources, then that SELECT's output names (an
    ORDER BY term tries the output names first), then each enclosing SELECT.
    A select list never reads its own output names, as in SQLite. A same-named
    column or alias elsewhere in the statement never decides it.
    The failure probe asks only about its current SELECT's sources.
    """
    key = column.name.lower()
    qualifier = column.table.lower()

    def output_match(select: exp.Select) -> list | None:
        if qualifier or any(_within(column, proj) for proj in select.expressions):
            return None
        for proj in select.expressions:
            if isinstance(proj, exp.Alias) and proj.alias.lower() == key:
                return [proj]
        return None

    select = column.find_ancestor(exp.Select)
    while select is not None:
        ordered = column.parent if isinstance(column.parent, exp.Ordered) else None
        if not local_source_only and ordered is not None and ordered.parent is select.args.get("order"):
            found = output_match(select)
            if found is not None:
                return found
        for source in _select_sources(select):
            if qualifier and source.alias_or_name.lower() != qualifier:
                continue
            for name, targets in _source_targets(source, col_kinds) or []:
                if name == key:
                    return targets
        if local_source_only:
            return None
        found = output_match(select)
        if found is not None:
            return found
        # A SELECT inside a derived FROM item is not lateral: its unresolved
        # columns cannot see the derived relation it defines. Without this
        # boundary, a same-named output in the enclosing SELECT resolves back
        # to this very projection and recursive type inference loops forever.
        parent = select.parent
        while parent is not None and not isinstance(parent, exp.Select):
            if isinstance(parent, exp.Subquery) and isinstance(parent.parent, (exp.From, exp.Join)):
                return None
            parent = parent.parent
        select = select.find_ancestor(exp.Select)
    return None


def _common_kind(kinds) -> str | None:
    """PostgreSQL common type for compatible numeric types, otherwise exact."""
    resolved = [kind for kind in kinds if kind is not None]
    if not resolved:
        return None
    numeric_kinds = {"int2", "int4", "int8", "numeric", "float4", "float8"}
    if len(set(resolved)) > 1 and not set(resolved) <= numeric_kinds:
        return None
    if len(set(resolved)) == 1 and resolved[0] not in numeric_kinds:
        return resolved[0]
    if "float8" in resolved:
        return "float8"
    if "float4" in resolved:
        return "float4"
    if "numeric" in resolved:
        return "numeric"
    if "int8" in resolved:
        return "int8"
    if "int4" in resolved:
        return "int4"
    return "int2"


def _comparison_kinds(left: str | None, right: str | None) -> tuple[str | None, str | None]:
    """Input types of PostgreSQL numeric comparison operators.

    Cross-width integer and floating operators keep their input widths. An
    exact input paired with a float uses float8, never a common REAL result
    type. NULLIF returns the resolved left input of this same operator.
    """
    left, right = left or right, right or left
    if left in _NUMBER_KINDS and right in _NUMBER_KINDS:
        if left in {"float4", "float8"} or right in {"float4", "float8"}:
            return (
                left if left in {"float4", "float8"} else "float8",
                right if right in {"float4", "float8"} else "float8",
            )
        if "numeric" in (left, right):
            return "numeric", "numeric"
    return left, right


def _expr_kind(
    node: exp.Expression | None,
    col_kinds: dict[str, str],
    alias_kinds: dict[str, str],
) -> str | None:
    """One type owner for validation, coercion, Decimal lowering and results.

    Derived and compound columns take all their source projections into
    account. An unknown string literal keeps PostgreSQL's contextual type.
    """
    if node is None:
        return None
    node = _unwrap_expr(node)
    if node.meta.get("kpi_kind") is not None:
        return node.meta["kpi_kind"]

    def kind(arg):
        return _expr_kind(arg, col_kinds, alias_kinds)

    if isinstance(node, exp.Anonymous):
        name = str(node.this).lower()
        if name.startswith(_DEC_PREFIX):
            generated = name[len(_DEC_PREFIX):]
            if generated == "cast_int2":
                return "int2"
            if generated == "cast_int4" or generated.startswith("int_int4_"):
                return "int4"
            if generated == "cast_int8" or generated.startswith("int_int8_"):
                return "int8"
            if generated == "float4_avg":
                return "float8"
            if generated == "cast_float4" or generated.startswith("float4_"):
                return "float4"
            if generated.startswith(("cast_", "int_")):
                return None
    if _is_utc_call(node):
        return "timestamp"
    if isinstance(node, exp.Literal) and node.is_number:
        raw = str(node.this)
        if _PG_INT_LITERAL_RE.fullmatch(raw):
            sign = -1 if raw.startswith("-") else 1
            digits = raw.lstrip("+-").lstrip("0") or "0"
            # Only convert a bounded significant portion. A longer literal is
            # NUMERIC; int(raw) here can raise before statement error handling.
            if len(digits) <= 19:
                value = sign * int(digits)
                if -2147483648 <= value <= 2147483647:
                    return "int4"
                if -9223372036854775808 <= value <= 9223372036854775807:
                    return "int8"
        return "numeric"
    if isinstance(node, exp.Boolean) or isinstance(node, (
        exp.EQ, exp.NEQ, exp.LT, exp.LTE, exp.GT, exp.GTE,
        exp.NullSafeEQ, exp.NullSafeNEQ, exp.Is, exp.Between, exp.In,
        exp.Like, exp.ILike, exp.Escape, exp.And, exp.Or, exp.Not, exp.Exists,
    )):
        return "boolean"
    if isinstance(node, exp.Column):
        key = node.name.lower()
        if node.find_ancestor(exp.Select) is not None:
            targets = _resolve_column(node, col_kinds) or []
            return _common_kind(
                col_kinds.get(target) if isinstance(target, str) else kind(target)
                for target in targets
            )
        return col_kinds.get(key) or (alias_kinds.get(key) if not node.table else None)
    if isinstance(node, (exp.Count, exp.RowNumber, exp.Rank, exp.DenseRank, exp.Ntile)):
        return "int8"
    if isinstance(node, exp.Length):
        return "int4"
    if isinstance(node, (exp.Add, exp.Sub, exp.Mul, exp.Div, exp.Mod)):
        operand_kinds = (kind(node.this), kind(node.expression))
        # PostgreSQL resolves REAL with integer/NUMERIC operators through float8;
        # the exact operand is not rounded to binary32 first. CASE/common
        # type resolution remains governed by _common_kind below.
        if "float4" in operand_kinds and any(
            operand in {"int2", "int4", "int8", "numeric"} for operand in operand_kinds
        ):
            result = "float8"
        else:
            result = _common_kind(operand_kinds) or "numeric"
        return "int4" if result == "int2" else result
    if isinstance(node, exp.Sum):
        operand = kind(node.this)
        return {"int2": "int8", "int4": "int8", "int8": "numeric"}.get(operand, operand)
    if isinstance(node, (exp.Neg, exp.Abs, exp.Round, exp.Min, exp.Max,
                         exp.Window, exp.Filter, *_VALUE_WINDOWS)):
        return _common_kind(kind(arg) for arg in (node.this, node.args.get("default")))
    if isinstance(node, exp.Avg):
        return "float8" if kind(node.this) in {"float4", "float8"} else "numeric"
    if isinstance(node, exp.Distinct):
        return _common_kind(kind(arg) for arg in node.expressions)
    if isinstance(node, exp.Nullif):
        return _comparison_kinds(kind(node.this), kind(node.expression))[0]
    if isinstance(node, (exp.Greatest, exp.Least, exp.Coalesce)):
        return _common_kind(kind(arg) for arg in (node.this, node.args.get("expression"), *node.expressions))
    if isinstance(node, exp.Case):
        return _common_kind(kind(arg) for arg in (
            node.args.get("default"), *(branch.args.get("true") for branch in node.args.get("ifs") or []),
        ))
    if isinstance(node, (exp.Upper, exp.Lower, exp.Trim, exp.Substring, exp.Concat, exp.DPipe)):
        return "text"
    if isinstance(node, (exp.Cast, exp.TryCast)):
        return _cast_target_kind(node.to)
    if isinstance(node, exp.Subquery) and isinstance(node.this, exp.Query):
        outputs = _output_targets(node.this, col_kinds)
        if outputs is not None and len(outputs) == 1:
            return _common_kind(col_kinds.get(t) if isinstance(t, str) else kind(t) for t in outputs[0][1])
    return None


def _is_utc_call(node: exp.Expression) -> bool:
    return isinstance(node, exp.Anonymous) and str(node.this).lower() == _UTC_FN


def _compare_as_utc(operand: exp.Expression) -> str | None:
    """Make one side of a timestamp comparison a UTC instant."""
    target = _unwrap_expr(operand)
    if _is_utc_call(target) or isinstance(target, exp.Null):
        return None
    if isinstance(target, exp.Literal) and target.is_string:
        instant = _utc_instant_text(target.this)
        if instant is None:
            return (
                f"This query on the $KPIs table is not supported: "
                f"invalid timestamp literal {target.this!r} in comparison."
            )
        target.replace(exp.Literal.string(instant))
        return None
    operand.replace(exp.Anonymous(this=_UTC_FN, expressions=[operand.copy()]))
    return None


def _parse_kpi_boolean_literal(raw: str) -> bool | None:
    value = raw.strip().lower()
    if value in {"true", "t", "yes", "y", "on", "1"}:
        return True
    if value in {"false", "f", "no", "n", "off", "0"}:
        return False
    return None


def _coerce_or_refuse_operand(
    kind: str, operand: exp.Expression,
) -> str | None:
    target = _unwrap_expr(operand)
    if kind in {"numeric", "float4", "float8"}:
        if isinstance(target, exp.Literal) and target.is_string:
            parsed = _parse_pg_numeric_literal(str(target.this))
            if parsed is None:
                return (
                    f"This query on the $KPIs table is not supported: "
                    f"invalid numeric literal {target.this!r} in comparison."
                )
            target.replace(_numeric_cast(exp.Literal.string(parsed), kind)
                           if kind == "float8" else exp.Literal.number(parsed))
        return None
    if kind in ("int2", "int4", "int8"):
        if isinstance(target, exp.Literal) and target.is_string:
            parsed = _parse_pg_int_literal(str(target.this), kind)
            if parsed is None:
                return (
                    f"This query on the $KPIs table is not supported: "
                    f"invalid integer literal {target.this!r} in comparison."
                )
            target.replace(exp.Literal.number(parsed))
        return None
    if kind == "boolean" and isinstance(target, exp.Literal) and target.is_string:
        value = _parse_kpi_boolean_literal(str(target.this))
        if value is None:
            return (
                "This query on the $KPIs table is not supported: "
                f"invalid Boolean literal {target.this!r}."
            )
        target.replace(exp.Boolean(this=value))
        return None
    if kind in ("text", "timestamp"):
        if _is_number_literal(target):
            return (
                "This query on the $KPIs table is not supported: "
                "cannot compare a text or timestamp KPI column with a numeric literal."
            )
    return None


def _check_and_coerce_pair(
    lhs: exp.Expression,
    rhs: exp.Expression,
    col_kinds: dict[str, str],
    alias_kinds: dict[str, str],
    *,
    operand_kinds: tuple[str | None, str | None] | None = None,
) -> str | None:
    l_kind, r_kind = operand_kinds if operand_kinds is not None else (
        _expr_kind(lhs, col_kinds, alias_kinds),
        _expr_kind(rhs, col_kinds, alias_kinds),
    )
    if l_kind is not None and r_kind is not None:
        if "boolean" in (l_kind, r_kind) and l_kind != r_kind:
            return (
                "This query on the $KPIs table is not supported: cannot compare "
                f"{l_kind} and {r_kind} KPI expressions."
            )
        num_set = _NUMBER_KINDS
        str_set = {"text", "timestamp"}
        if (l_kind in num_set and r_kind in str_set) or (l_kind in str_set and r_kind in num_set):
            return (
                "This query on the $KPIs table is not supported: "
                f"cannot compare {l_kind} and {r_kind} KPI expressions."
            )
        if l_kind != r_kind and not (l_kind in num_set and r_kind in num_set):
            return (
                "This query on the $KPIs table is not supported: "
                f"cannot compare {l_kind} and {r_kind} KPI expressions."
            )
        if {l_kind, r_kind} == {"text", "timestamp"}:
            return (
                "This query on the $KPIs table is not supported: "
                "cannot compare text and timestamp KPI columns without an explicit cast."
            )
        if l_kind == "timestamp":
            return _compare_as_utc(lhs) or _compare_as_utc(rhs)
        for operand, kind, resolved in zip(
            (lhs, rhs), (l_kind, r_kind), _comparison_kinds(l_kind, r_kind),
        ):
            if resolved != kind:
                operand.replace(_numeric_cast(operand.copy(), resolved))
        return None
    if l_kind is not None:
        err = _coerce_or_refuse_operand(l_kind, rhs)
        if err is None and l_kind == "timestamp":
            err = _compare_as_utc(lhs) or _compare_as_utc(rhs)
        return err
    if r_kind is not None:
        err = _coerce_or_refuse_operand(r_kind, lhs)
        if err is None and r_kind == "timestamp":
            err = _compare_as_utc(rhs) or _compare_as_utc(lhs)
        return err
    return None


def _validate_and_normalize_kpi_types(
    tree: exp.Select, col_kinds: dict[str, str], *, input_dialect: str = "postgres",
) -> str | None:
    alias_kinds: dict[str, str] = {}
    for proj in tree.expressions:
        if isinstance(proj, exp.Alias):
            alias_name = proj.alias.lower()
            if alias_name and alias_name not in col_kinds:
                inferred = _expr_kind(proj.this, col_kinds, {})
                if inferred is not None:
                    alias_kinds[alias_name] = inferred

    temporal_error = _normalize_temporal_casts(tree, col_kinds, alias_kinds)
    if temporal_error is not None:
        return temporal_error

    is_pg = (input_dialect or "postgres").lower() in ("postgres", "postgresql")

    def coerce_contextual_case(node: exp.Expression, target_kind: str) -> str | None:
        if isinstance(node, exp.Literal) and node.is_string:
            return _coerce_or_refuse_operand(target_kind, node)
        if not isinstance(node, exp.Case):
            return None
        arms = [
            node.args.get("default"),
            *(branch.args.get("true") for branch in node.args.get("ifs") or []),
        ]
        arms = [arm for arm in arms if isinstance(arm, exp.Expression)]
        kinds = [_expr_kind(arm, col_kinds, alias_kinds) for arm in arms]
        known = [kind for kind in kinds if kind is not None]
        nested_kind = _common_kind(known)
        if known and nested_kind is None:
            return "CASE result expressions must have compatible types."
        if nested_kind is not None and _common_kind((target_kind, nested_kind)) is None:
            return "CASE result expression is incompatible with its enclosing type."
        for arm in arms:
            error = coerce_contextual_case(arm, target_kind)
            if error is not None:
                return error
        return None

    for node in list(tree.find_all(exp.Expression)):
        if isinstance(node, exp.TryCast):
            return (
                "This query on the $KPIs table is not supported: "
                "TRY_CAST is not supported on the $KPIs table."
            )
        if isinstance(node, (exp.Like, exp.ILike)):
            lhs = _unwrap_expr(node.this)
            rhs = _unwrap_expr(node.expression) if isinstance(node.expression, exp.Expression) else None
            lhs_kind = _expr_kind(lhs, col_kinds, alias_kinds)
            rhs_kind = _expr_kind(rhs, col_kinds, alias_kinds) if rhs is not None else None
            if (
                (lhs_kind != "text" and not isinstance(lhs, exp.Null)
                 and not (isinstance(lhs, exp.Literal) and lhs.is_string))
                or (rhs_kind is not None and rhs_kind != "text")
                or (rhs_kind is None and not isinstance(rhs, exp.Null)
                    and not (isinstance(rhs, exp.Literal) and rhs.is_string))
                or rhs is None
                or isinstance(rhs, (exp.Any, exp.All))
            ):
                return (
                    "This query on the $KPIs table is not supported: "
                    "LIKE and ILIKE require text KPI expressions."
                )
            if (
                is_pg
                and not isinstance(node.parent, exp.Escape)
                and isinstance(rhs, exp.Literal)
                and rhs.is_string
                and "\\" in str(rhs.this)
            ):
                node.replace(
                    exp.Escape(
                        this=node.copy(),
                        expression=exp.Literal.string("\\"),
                    )
                )
        elif isinstance(node, exp.Cast):
            target_kind = _cast_target_kind(node.to)
            if target_kind is None:
                return (
                    "This query on the $KPIs table is not supported: "
                    f"unsupported CAST target type {node.to.sql(dialect='postgres')!r}."
                )
            inner = _unwrap_expr(node.this)
            inner_kind = _expr_kind(inner, col_kinds, alias_kinds)
            if target_kind in {"numeric", "float4", "float8"}:
                if isinstance(inner, exp.Literal) and inner.is_string:
                    parsed = _parse_pg_numeric_literal(str(inner.this))
                    if parsed is None:
                        return (
                            "This query on the $KPIs table is not supported: "
                            f"invalid numeric literal {inner.this!r} in CAST."
                        )
                    inner.replace(exp.Literal.number(parsed))
                elif inner_kind in ("text", "timestamp"):
                    return (
                        "This query on the $KPIs table is not supported: "
                        "cannot cast a text or timestamp KPI column to numeric."
                    )
            elif target_kind in ("int2", "int4", "int8"):
                if isinstance(inner, exp.Literal) and inner.is_string:
                    parsed = _parse_pg_int_literal(str(inner.this), target_kind)
                    if parsed is None:
                        return (
                            "This query on the $KPIs table is not supported: "
                            f"invalid integer literal {inner.this!r} in CAST."
                        )
                    inner.replace(exp.Literal.number(parsed))
                elif inner_kind in ("text", "timestamp", "numeric", "float4", "float8"):
                    return (
                        "This query on the $KPIs table is not supported: "
                        f"cannot cast a {inner_kind} KPI column to integer."
                    )

        elif isinstance(node, (exp.Length, exp.Lower, exp.Upper, exp.Trim, exp.Substring)):
            value = node.this
            value_kind = _expr_kind(value, col_kinds, alias_kinds)
            if (value_kind != "text" and not isinstance(value, exp.Null)
                    and not (isinstance(value, exp.Literal) and value.is_string)):
                return (
                    "This query on the $KPIs table is not supported: "
                    f"{node.sql_name()} requires a text argument; cast it explicitly to TEXT."
                )
            if isinstance(node, exp.Trim):
                trim_chars = node.args.get("expression")
                if isinstance(trim_chars, exp.Expression):
                    trim_kind = _expr_kind(trim_chars, col_kinds, alias_kinds)
                    if (trim_kind != "text" and not isinstance(trim_chars, exp.Null)
                            and not (isinstance(trim_chars, exp.Literal) and trim_chars.is_string)):
                        return (
                            "This query on the $KPIs table is not supported: "
                            "TRIM character arguments must be text."
                        )
            if isinstance(node, exp.Substring):
                for arg_name in ("start", "length"):
                    arg = node.args.get(arg_name)
                    if not isinstance(arg, exp.Expression) or isinstance(arg, exp.Null):
                        continue
                    arg_kind = _expr_kind(arg, col_kinds, alias_kinds)
                    if arg_kind not in {"int2", "int4", "int8"}:
                        return (
                            "This query on the $KPIs table is not supported: "
                            "SUBSTRING position and length arguments must be integers."
                        )

        elif isinstance(node, exp.DPipe):
            for operand in (node.this, node.expression):
                operand_kind = _expr_kind(operand, col_kinds, alias_kinds)
                if (operand_kind != "text" and not isinstance(operand, exp.Null)
                        and not (isinstance(operand, exp.Literal) and operand.is_string)):
                    return (
                        "This query on the $KPIs table is not supported: "
                        "the text concatenation operator requires text operands."
                    )

        elif isinstance(
            node,
            (
                exp.Add, exp.Sub, exp.Mul, exp.Div, exp.Mod,
                exp.Neg, exp.Abs, exp.Round, exp.Sum, exp.Avg,
            ),
        ):
            if isinstance(node, exp.Neg) and _is_number_literal(node):
                continue
            operands = [
                op for op in (node.this, node.args.get("expression"))
                if isinstance(op, exp.Expression)
            ]
            for op in operands:
                op_unwrapped = _unwrap_expr(op)
                op_kind = _expr_kind(op_unwrapped, col_kinds, alias_kinds)
                if op_kind == "boolean":
                    return (
                        "This query on the $KPIs table is not supported: "
                        "numeric operators and aggregates cannot use Boolean operands."
                    )
                if op_kind in ("text", "timestamp") or (
                    isinstance(op_unwrapped, exp.Literal) and op_unwrapped.is_string
                ):
                    return (
                        "This query on the $KPIs table is not supported: "
                        "numeric operators and aggregates require numeric KPI operands."
                    )

        elif isinstance(node, (exp.And, exp.Or, exp.Not)):
            operands = [node.this]
            if isinstance(node, (exp.And, exp.Or)):
                operands.append(node.expression)
            for operand in operands:
                operand_kind = _expr_kind(operand, col_kinds, alias_kinds)
                if operand_kind is None:
                    err = _coerce_or_refuse_operand("boolean", operand)
                    if err is not None:
                        return err
                    operand_kind = _expr_kind(operand, col_kinds, alias_kinds)
                if operand_kind is not None and operand_kind != "boolean":
                    return (
                        "This query on the $KPIs table is not supported: "
                        "AND, OR, and NOT operands must be Boolean."
                    )

        elif isinstance(node, (exp.Coalesce, exp.Nullif)):
            args = [
                a for a in (node.this, node.args.get("expression"), *(node.expressions or []))
                if isinstance(a, exp.Expression)
            ]
            resolved_kinds = [
                k for k in (_expr_kind(a, col_kinds, alias_kinds) for a in args)
                if k is not None
            ]
            if resolved_kinds:
                common = _common_kind(resolved_kinds)
                if common is None:
                    return (
                        "This query on the $KPIs table is not supported: "
                        "COALESCE/NULLIF arguments must have compatible types."
                    )
                for arg in args:
                    if _expr_kind(arg, col_kinds, alias_kinds) is None:
                        err = coerce_contextual_case(arg, common)
                        if err is not None:
                            return err

        elif isinstance(
            node,
            (exp.EQ, exp.NEQ, exp.LT, exp.LTE, exp.GT, exp.GTE, exp.NullSafeEQ, exp.NullSafeNEQ),
        ):
            err = _check_and_coerce_pair(node.this, node.expression, col_kinds, alias_kinds)
            if err is not None:
                return err

        elif isinstance(node, exp.Between):
            for bound in (node.args.get("low"), node.args.get("high")):
                if isinstance(bound, exp.Expression):
                    err = _check_and_coerce_pair(node.this, bound, col_kinds, alias_kinds)
                    if err is not None:
                        return err

        elif isinstance(node, exp.In):
            query = node.args.get("query")
            if query is not None:
                err = _check_and_coerce_pair(node.this, query, col_kinds, alias_kinds)
                if err is not None:
                    return err
            for item in node.expressions or []:
                if isinstance(item, exp.Expression):
                    err = _check_and_coerce_pair(node.this, item, col_kinds, alias_kinds)
                    if err is not None:
                        return err

        elif isinstance(node, (exp.Where, exp.Having)) or (
            isinstance(node, exp.Join) and isinstance(node.args.get("on"), exp.Expression)
        ) or (
            isinstance(node, exp.If)
            and not (isinstance(node.parent, exp.Case) and node.parent.this is not None)
        ):
            predicate = node.args.get("on") if isinstance(node, exp.Join) else node.this
            if isinstance(predicate, exp.Expression):
                predicate_kind = _expr_kind(predicate, col_kinds, alias_kinds)
                if predicate_kind is None:
                    err = _coerce_or_refuse_operand("boolean", predicate)
                    if err is not None:
                        return err
                    predicate_kind = _expr_kind(predicate, col_kinds, alias_kinds)
                if predicate_kind is not None and predicate_kind != "boolean":
                    return (
                        "This query on the $KPIs table is not supported: "
                        "WHERE, HAVING, JOIN, and CASE conditions must be Boolean."
                    )

        elif isinstance(node, exp.Case):
            result_arms = [
                node.args.get("default"),
                *(branch.args.get("true") for branch in node.args.get("ifs") or []),
            ]
            result_kinds = [
                _expr_kind(arm, col_kinds, alias_kinds)
                for arm in result_arms if isinstance(arm, exp.Expression)
            ]
            known = [kind for kind in result_kinds if kind is not None]
            common = _common_kind(known)
            if known and common is None:
                return (
                    "This query on the $KPIs table is not supported: "
                    "CASE result expressions must have compatible types."
                )
            if common is not None:
                for arm in result_arms:
                    if isinstance(arm, exp.Expression):
                        err = coerce_contextual_case(arm, common)
                        if err is not None:
                            return (
                                "This query on the $KPIs table is not supported: "
                                "CASE result literals must match the inferred branch type."
                            )

    # Children must be normalized before copying a selector or WHEN expression.
    for node in reversed(list(tree.find_all(exp.Case))):
        if node.this is None:
            continue
        for branch in node.args.get("ifs") or []:
            # Resolve each equality without changing the shared numeric
            # selector's type for a later comparison. Resolve types before
            # copying: detached columns have lost their SELECT source scope.
            operand_kinds = (
                _expr_kind(node.this, col_kinds, alias_kinds),
                _expr_kind(branch.this, col_kinds, alias_kinds),
            )
            pair = exp.EQ(this=node.this.copy(), expression=branch.this.copy())
            err = _check_and_coerce_pair(
                pair.this, pair.expression, col_kinds, alias_kinds,
                operand_kinds=operand_kinds,
            )
            if err is not None:
                return err
            if operand_kinds[0] not in _NUMBER_KINDS:
                node.set("this", pair.this)
            branch.set("this", pair.expression)
    return None


def _temporal_literal_text(raw: str, dtype: exp.DataType.Type) -> str | None:
    try:
        val = datetime.fromisoformat(raw.strip())
    except ValueError:
        return None
    if dtype in _DATE_TYPES:
        return val.date().isoformat()
    if dtype in _NAIVE_TIMESTAMP_TYPES:
        val = val.replace(tzinfo=None)
    return _utc_instant_text(val)


def _normalize_temporal_casts(
    tree: exp.Select, col_kinds: dict[str, str], alias_kinds: dict[str, str],
) -> str | None:
    """Evaluate DATE/TIMESTAMP casts the private relation cannot run itself.

    A string literal becomes its validated date or UTC instant text, and a
    timestamp expression cast to a timestamp becomes its UTC instant. Any
    other conversion to a date or timestamp refuses.
    """
    # Innermost first, so a nested cast is already normalised when its parent is read.
    for node in reversed(list(tree.find_all(exp.Cast))):
        if isinstance(node, exp.TryCast) or not isinstance(node.to, exp.DataType):
            continue
        dtype = node.to.this
        if dtype not in _DATE_TYPES | _NAIVE_TIMESTAMP_TYPES | _ZONED_TIMESTAMP_TYPES:
            continue
        inner = _unwrap_expr(node.this)
        if isinstance(inner, exp.Literal) and inner.is_string:
            text = _temporal_literal_text(str(inner.this), dtype)
            if text is None:
                return (
                    "This query on the $KPIs table is not supported: "
                    f"invalid date or timestamp literal {inner.this!r} in CAST."
                )
            node.replace(exp.Literal.string(text))
        elif (
            dtype not in _DATE_TYPES
            and _expr_kind(inner, col_kinds, alias_kinds) == "timestamp"
        ):
            node.replace(exp.Anonymous(this=_UTC_FN, expressions=[node.this.copy()]))
        else:
            return (
                "This query on the $KPIs table is not supported: "
                "only a date or timestamp literal, or evaluated_at cast to a "
                f"timestamp, can be cast to {node.to.sql(dialect='postgres')}."
            )
    return None


def _dec_call(name: str, *args: exp.Expression) -> exp.Expression:
    return exp.Anonymous(this=f"{_DEC_PREFIX}{name}", expressions=list(args))


def _exact(node: exp.Expression | None) -> exp.Expression | None:
    """A number literal becomes text, so SQLite never parses it as a float."""
    if node is None:
        return None
    target = _unwrap_expr(node)
    if isinstance(target, exp.Literal) and target.is_number:
        return exp.Literal.string(str(target.this))
    if _is_number_literal(target) and isinstance(target, exp.Neg):
        return exp.Literal.string(f"-{target.this.this}")
    return node


def _ordered_decimal(call: exp.Expression) -> exp.Expression:
    return exp.Collate(this=call, expression=exp.Var(this=_DECIMAL_COLLATION))


def _exact_decimal_nodes(tree: exp.Select, col_kinds: dict[str, str]) -> set[int]:
    """Use the same scope-aware types as validation and boundary coercion."""
    return {id(node) for node in tree.walk() if _expr_kind(node, col_kinds, {}) == "numeric"}


def _numeric_cast(node: exp.Expression, kind: str) -> exp.Cast:
    dtype = {"float8": "DOUBLE", "float4": "REAL", "numeric": "NUMERIC"}[kind]
    return exp.Cast(this=node, to=exp.DataType.build(dtype))


def _alias_query_outputs(query: exp.Query, names: list[str], col_kinds: dict[str, str]) -> list[str]:
    """Rename output positions without changing input alias references or rows."""
    first = query
    while isinstance(first, (exp.Subquery, exp.SetOperation)):
        # A set ORDER BY reads its output names; ordinals survive renaming.
        public = [name for name, _ in _output_targets(first, col_kinds) or []]
        for ordered in first.args.get("order", exp.Order()).expressions:
            column = ordered.this
            if isinstance(column, exp.Column) and not column.table and column.name.lower() in public:
                ordered.set("this", exp.Literal.number(public.index(column.name.lower()) + 1))
        first = first.this
    public = [projection.alias_or_name for projection in first.expressions]
    projections = {id(projection): projection for projection in first.expressions}
    for column in list(first.find_all(exp.Column)):
        targets = _resolve_column(column, col_kinds)
        if targets and len(targets) == 1 and id(targets[0]) in projections:
            projection = projections[id(targets[0])]
            column.replace((projection.this if isinstance(projection, exp.Alias) else projection).copy())
    first.set("expressions", [
        exp.alias_(projection.this if isinstance(projection, exp.Alias) else projection, name, quoted=True)
        for projection, name in zip(first.expressions, names)
    ])
    return public


def _coerce_query_outputs(query: exp.Query, kinds: list[str | None], col_kinds: dict[str, str]) -> None:
    """Coerce completed query outputs, preserving inner set membership."""
    inner = query
    while isinstance(inner, exp.Subquery):
        inner = inner.this
    outputs = _output_targets(inner, col_kinds) or []
    actual = [
        _common_kind(col_kinds.get(t) if isinstance(t, str) else _expr_kind(t, col_kinds, {}) for t in targets)
        for _, targets in outputs
    ]
    compound_branch = isinstance(query.parent, exp.SetOperation) and isinstance(query, (exp.Subquery, exp.SetOperation))
    if not compound_branch and not any(wanted is not None and wanted != found for wanted, found in zip(kinds, actual)):
        return
    if compound_branch or isinstance(inner, exp.SetOperation):
        # Cast the rows the inner operation produced, not its leaf SELECTs.
        renamed = inner.copy()
        internal_names = [f"_kpi_col_{i}" for i in range(len(outputs))]
        public_names = _alias_query_outputs(renamed, internal_names, col_kinds)
        wrapper = exp.select(*[
            exp.alias_(exp.column(internal, table="_kpi_set", quoted=True), public, quoted=True)
            for internal, public in zip(internal_names, public_names)
        ]).from_(renamed.subquery("_kpi_set"))
        (query if compound_branch else inner).replace(wrapper)
        inner = wrapper
    for projection, found, wanted in zip(inner.expressions, actual, kinds):
        if wanted is None or wanted == found:
            continue
        if isinstance(projection, exp.Alias):
            projection.set("this", _numeric_cast(projection.this.copy(), wanted))
        else:
            name = projection.alias_or_name or projection.sql(dialect="sqlite")
            projection.replace(exp.alias_(_numeric_cast(projection.copy(), wanted), name, quoted=True))


def _normalize_numeric_boundaries(tree: exp.Select, col_kinds: dict[str, str]) -> str | None:
    """Coerce compatible inputs before a value/storage-class boundary.

    NUMERIC casts use the existing exact Decimal lowering. A floating cast is
    approximate only when the query or input metadata explicitly requests it.
    """
    if tree.find(exp.SetOperation) is not None:
        for select in reversed(list(tree.find_all(exp.Select))):
            projections = []
            source_columns: dict[int, list[tuple[str, str]]] = {}
            for projection in select.expressions:
                if not _is_star(projection):
                    projections.append(
                        projection if isinstance(projection, (exp.Alias, exp.Column))
                        or select.find_ancestor(exp.SetOperation) is None
                        else exp.alias_(projection, projection.sql(dialect="sqlite"), quoted=True)
                    )
                    continue
                qualifier = projection.table.lower() if isinstance(projection, exp.Column) else ""
                for source in _select_sources(select):
                    if qualifier and source.alias_or_name.lower() != qualifier:
                        continue
                    if id(source) not in source_columns:
                        outputs = _source_targets(source, col_kinds) or []
                        names = [name for name, _ in outputs]
                        internal_names = list(names)
                        if isinstance(source, exp.Subquery) and len(set(names)) != len(names):
                            # A star reads positions, including repeated labels.
                            # Give those positions distinct names before expanding it.
                            for i, name in enumerate(names):
                                if names.count(name) > 1:
                                    internal = f"_kpi_col_{i}"
                                    while internal in names:
                                        internal += "_"
                                    internal_names[i] = internal
                            names = _alias_query_outputs(source.this, internal_names, col_kinds)
                        source_columns[id(source)] = list(zip(internal_names, names))
                    for internal, public in source_columns[id(source)]:
                        column = exp.column(internal, table=source.alias_or_name, quoted=True)
                        projections.append(exp.alias_(column, public, quoted=True) if internal != public else column)
            select.set("expressions", projections)

    def kind(node):
        return col_kinds.get(node) if isinstance(node, str) else _expr_kind(node, col_kinds, {})

    def coerce(targets, common):
        for target in targets:
            if kind(target) in {"text", "timestamp"}:
                return "This query on the $KPIs table is not supported: incompatible numeric result types."
            if isinstance(target, str) or kind(target) == common:
                continue
            target.replace(_numeric_cast(target.copy(), common))
        return None

    for query in reversed(list(tree.find_all(exp.SetOperation))):
        outputs = _output_targets(query, col_kinds) or []
        kinds = [_common_kind(kind(t) for t in targets) for _, targets in outputs]
        kinds = [common if common in {"numeric", "float4", "float8"} else None for common in kinds]
        for branch in (query.left, query.right):
            _coerce_query_outputs(branch, kinds, col_kinds)
    for membership in tree.find_all(exp.In):
        query = membership.args.get("query")
        if query is not None:
            outputs = _output_targets(query.this, col_kinds) if isinstance(query, exp.Subquery) else None
            if outputs is None or len(outputs) != 1:
                continue  # SQLite reports an invalid column count itself.
            left, right = _comparison_kinds(kind(membership.this), _common_kind(kind(t) for t in outputs[0][1]))
            if left in {"numeric", "float4", "float8"}:
                error = coerce([membership.this], left)
                if error:
                    return error
            if right in {"numeric", "float4", "float8"}:
                _coerce_query_outputs(query, [right], col_kinds)
        else:
            targets = [membership.this, *membership.expressions]
            common = _common_kind(kind(t) for t in targets)
            if common in {"float4", "float8"}:
                error = coerce(targets, common)
                if error:
                    return error
    # Coerce descendants before an outer cast copies their expression tree.
    for node in reversed(list(tree.walk(bfs=False))):
        targets = []
        if isinstance(node, exp.Nullif):
            left, right = _comparison_kinds(kind(node.this), kind(node.expression))
            for operand, resolved in ((node.this, left), (node.expression, right)):
                if resolved in {"numeric", "float4", "float8"}:
                    error = coerce([operand], resolved)
                    if error:
                        return error
            continue
        if isinstance(node, (exp.Greatest, exp.Least, exp.Coalesce)):
            targets = [node.this, node.args.get("expression"), *node.expressions]
        elif isinstance(node, _VALUE_WINDOWS):
            targets = [node.this, node.args.get("default")]
        elif isinstance(node, exp.Case):
            targets = [node.args.get("default"), *(b.args.get("true") for b in node.args.get("ifs") or [])]
        elif isinstance(node, exp.Between):
            # BETWEEN resolves its two comparisons independently.
            if any(kind(t) in {"float4", "float8"} for t in (node.this, node.args["low"], node.args["high"])):
                comparison = exp.And(
                    this=exp.GTE(this=node.this.copy(), expression=node.args["low"].copy()),
                    expression=exp.LTE(this=node.this.copy(), expression=node.args["high"].copy()),
                )
                if node.args.get("symmetric"):
                    comparison = exp.Or(this=exp.Paren(this=comparison), expression=exp.Paren(this=exp.And(
                        this=exp.GTE(this=node.this.copy(), expression=node.args["high"].copy()),
                        expression=exp.LTE(this=node.this.copy(), expression=node.args["low"].copy()),
                    )))
                node.replace(exp.Paren(this=comparison))
        targets = [t for t in targets if t is not None]
        common = _common_kind(kind(t) for t in targets)
        if common in {"numeric", "float4", "float8"}:
            error = coerce(targets, common)
            if error:
                return error
    return None


def _lower_simple_case_comparisons(tree: exp.Select, col_kinds: dict[str, str]) -> None:
    """Keep SQLite's single selector evaluation and lazy WHEN/result arms."""
    for node in tree.find_all(exp.Case):
        selector_kind = _expr_kind(node.this, col_kinds, {})
        if selector_kind not in _NUMBER_KINDS:
            continue
        for branch in node.args.get("ifs") or []:
            pair = _comparison_kinds(selector_kind, _expr_kind(branch.this, col_kinds, {}))
            collation = _FLOAT_COLLATION if any(k in {"float4", "float8"} for k in pair) else _DECIMAL_COLLATION
            branch.set("this", exp.Collate(
                this=_dec_call("cast", branch.this), expression=exp.Var(this=collation),
            ))
        # The existing Decimal cast serializes integers/decimals exactly and
        # floats by repr. A native TEXT cast would lose float significant digits.
        # Only the WHEN carries a collation, so each equality chooses its own.
        node.set("this", _dec_call("cast", node.this))


def _is_star(node: exp.Expression) -> bool:
    return isinstance(node, exp.Star) or (
        isinstance(node, exp.Column) and isinstance(node.this, exp.Star)
    )


def _pg_integer_operation(kind: str, operation: str, left: object, right: object = None) -> int | None:
    if left is None or (operation not in {"neg", "abs"} and right is None):
        return None
    lhs = int(left)
    rhs = int(right) if right is not None else None
    try:
        if operation == "add":
            result = lhs + rhs
        elif operation == "sub":
            result = lhs - rhs
        elif operation == "mul":
            result = lhs * rhs
        elif operation == "div":
            if rhs == 0:
                raise ZeroDivisionError
            result = (abs(lhs) // abs(rhs)) * (-1 if (lhs < 0) != (rhs < 0) else 1)
        elif operation == "mod":
            if rhs == 0:
                raise ZeroDivisionError
            quotient = (abs(lhs) // abs(rhs)) * (-1 if (lhs < 0) != (rhs < 0) else 1)
            result = lhs - quotient * rhs
        elif operation == "neg":
            result = -lhs
        elif operation == "abs":
            result = abs(lhs)
        else:
            raise ValueError(operation)
    except ZeroDivisionError as exc:
        raise _numeric_error(_PG_DIVISION_BY_ZERO) from exc
    low, high = ((-2147483648, 2147483647) if kind == "int4" else
                 (-9223372036854775808, 9223372036854775807))
    if not low <= result <= high:
        raise _numeric_error("integer out of range")
    return result


def _pg_integer_cast(kind: str, value: object) -> int | None:
    if value is None:
        return None
    try:
        numeric = value if isinstance(value, Decimal) else Decimal(str(value))
        result = int(numeric.to_integral_value(rounding=ROUND_HALF_UP))
    except (ValueError, TypeError, OverflowError, InvalidOperation) as exc:
        raise _numeric_error("invalid input syntax for integer") from exc
    low, high = {
        "int2": (-32768, 32767), "int4": (-2147483648, 2147483647),
        "int8": (-9223372036854775808, 9223372036854775807),
    }[kind]
    if not low <= result <= high:
        raise _numeric_error("smallint out of range" if kind == "int2" else "integer out of range")
    return result


def _pg_float4_cast(value: object) -> float | None:
    if value is None:
        return None
    try:
        original = Decimal(str(value))
        result = struct.unpack("!f", struct.pack("!f", float(value)))[0]
        if original.is_finite() and (not Decimal(str(result)).is_finite() or (original != 0 and result == 0)):
            raise _numeric_error("real out of range")
        return result
    except (ValueError, TypeError, OverflowError, InvalidOperation, struct.error) as exc:
        raise _numeric_error("real out of range") from exc


def _pg_float4_operation(operation: str, left: object, right: object = None) -> float | None:
    if left is None or (operation not in {"neg", "abs"} and right is None):
        return None
    lhs = float(left)
    rhs = float(right) if right is not None else None
    try:
        if operation == "add":
            value = lhs + rhs
        elif operation == "sub":
            value = lhs - rhs
        elif operation == "mul":
            value = lhs * rhs
        elif operation == "div":
            if rhs == 0:
                raise ZeroDivisionError
            value = lhs / rhs
        elif operation == "mod":
            if rhs == 0:
                raise ZeroDivisionError
            value = lhs % rhs
        elif operation == "neg":
            value = -lhs
        elif operation == "abs":
            value = abs(lhs)
        else:
            raise ValueError(operation)
    except ZeroDivisionError as exc:
        raise _numeric_error(_PG_DIVISION_BY_ZERO) from exc
    return _pg_float4_cast(value)


def _lower_pg_casts(tree: exp.Select) -> None:
    for node in reversed(list(tree.walk(bfs=False))):
        if not isinstance(node, exp.Cast):
            continue
        target_kind = _cast_target_kind(node.to)
        if target_kind in {"int2", "int4", "int8"}:
            node.replace(exp.Anonymous(
                this=f"{_DEC_PREFIX}cast_{target_kind}", expressions=[node.this.copy()],
            ))
        elif target_kind == "float4":
            node.replace(exp.Anonymous(
                this=f"{_DEC_PREFIX}cast_float4", expressions=[node.this.copy()],
            ))


def _lower_integer_operations(tree: exp.Select, col_kinds: dict[str, str]) -> None:
    """Lower integer arithmetic before casts erase their operand type."""
    mapping = {
        exp.Add: "add", exp.Sub: "sub", exp.Mul: "mul", exp.Div: "div",
        exp.Mod: "mod", exp.Neg: "neg", exp.Abs: "abs",
    }
    for node in reversed(list(tree.walk(bfs=False))):
        operation = mapping.get(type(node))
        if operation is None:
            continue
        kind = _expr_kind(node, col_kinds, {})
        if kind not in ("int4", "int8"):
            continue
        args = [node.this.copy()]
        if operation not in {"neg", "abs"}:
            args.append(node.expression.copy())
        node.replace(exp.Anonymous(this=f"{_DEC_PREFIX}int_{kind}_{operation}", expressions=args))


def _lower_float4_operations(tree: exp.Select, col_kinds: dict[str, str]) -> None:
    """Round REAL arithmetic and aggregates at PostgreSQL float4 boundaries."""
    mapping = {
        exp.Add: "add", exp.Sub: "sub", exp.Mul: "mul", exp.Div: "div",
        exp.Mod: "mod", exp.Neg: "neg", exp.Abs: "abs",
    }
    for node in reversed(list(tree.walk(bfs=False))):
        if isinstance(node, exp.Sum) and _expr_kind(node.this, col_kinds, {}) == "float4":
            node.replace(exp.Anonymous(this=f"{_DEC_PREFIX}float4_sum", expressions=[node.this.copy()]))
            continue
        if isinstance(node, exp.Avg) and _expr_kind(node.this, col_kinds, {}) == "float4":
            node.replace(exp.Anonymous(this=f"{_DEC_PREFIX}float4_avg", expressions=[node.this.copy()]))
            continue
        operation = mapping.get(type(node))
        if operation is None or _expr_kind(node, col_kinds, {}) != "float4":
            continue
        args = [node.this.copy()]
        if operation not in {"neg", "abs"}:
            args.append(node.expression.copy())
        node.replace(exp.Anonymous(this=f"{_DEC_PREFIX}float4_{operation}", expressions=args))
    # A CASE/COALESCE/etc can select an integer arm while its PostgreSQL common
    # type is REAL. Casting the completed expression reproduces that boundary.
    for node in reversed(list(tree.walk(bfs=False))):
        if isinstance(node, (exp.Case, exp.Coalesce, exp.Nullif, exp.Greatest, exp.Least)) and _expr_kind(node, col_kinds, {}) == "float4":
            node.replace(exp.Anonymous(this=f"{_DEC_PREFIX}cast_float4", expressions=[node.copy()]))


def _validate_exact_decimals(tree: exp.Select, dec: set[int]) -> str | None:
    for window in tree.find_all(exp.Window):
        spec, order = window.args.get("spec"), window.args.get("order")
        if (spec is not None and str(spec.args.get("kind")).upper() == "RANGE"
                and any(isinstance(spec.args.get(side), exp.Expression) for side in ("start", "end"))
                and order is not None and any(id(key.this) in dec for key in order.expressions)):
            return (
                "This query on the $KPIs table is not supported: "
                "numeric offset RANGE frames over decimal KPI keys need exact "
                "frame membership; use a ROWS or unbounded RANGE frame."
            )
    supported = (
        exp.Abs, exp.Round, exp.Sum, exp.Avg, exp.Min, exp.Max, exp.Count,
        exp.Coalesce, exp.Nullif, exp.Case, exp.If, exp.Cast,
        exp.Greatest, exp.Least, *_VALUE_WINDOWS,
    )
    for node in tree.find_all(exp.Func):
        if not isinstance(node, supported) and any(id(arg) in dec for arg in node.iter_expressions()):
            return (
                "This query on the $KPIs table is not supported: "
                f"{node.sql_name()} has no exact decimal implementation."
            )
    return None


def _lower_exact_decimals(tree: exp.Select, dec: set[int], approximate: set[int]) -> None:
    """Route every decimal operation through the exact ``Decimal`` functions."""
    def is_dec(node: exp.Expression | None) -> bool:
        return node is not None and id(node) in dec

    def compare(node: exp.Expression, left: exp.Expression, right: exp.Expression) -> exp.Expression:
        return node.__class__(
            this=_dec_call("cmp", _exact(left), _exact(right)),
            expression=exp.Literal.number(0),
        )

    for node in reversed(list(tree.walk(bfs=False))):
        replacement: exp.Expression | None = None
        if isinstance(node, exp.Literal) and is_dec(node):
            replacement = _ordered_decimal(_dec_call("cast", _exact(node)))
        elif type(node) in _DEC_OP_BY_NODE and is_dec(node):
            operands = [op for op in (node.this, node.args.get("expression")) if op is not None]
            replacement = _ordered_decimal(
                _dec_call(_DEC_OP_BY_NODE[type(node)], *(_exact(op) for op in operands))
            )
        elif isinstance(node, (exp.Div, exp.Mod)):
            # Integer division by zero is an error, as in PostgreSQL.
            node.set("expression", _dec_call("nonzero", node.expression))
        elif isinstance(node, exp.Round) and is_dec(node):
            places = node.args.get("decimals")
            args = [_exact(node.this)] + ([_exact(places)] if places is not None else [])
            replacement = _ordered_decimal(_dec_call("round", *args))
        elif isinstance(node, exp.Subquery) and is_dec(node):
            # A scalar SELECT is a value boundary. Its SQLite result is stored
            # as text, so carry the exact-decimal collation onto the scalar
            # value before an enclosing MIN/MAX, ORDER BY, DISTINCT, or
            # comparison consumes it. Do not alter relation-producing or IN
            # subqueries; their rows/columns retain their own projection types.
            parent = node.parent
            # Parentheses and generated nested Subquery wrappers are
            # transparent: classify the eventual consumer, not the immediate
            # AST parent, or a derived relation receives scalar collation.
            while isinstance(parent, (exp.Subquery, exp.Paren)):
                parent = parent.parent
            if not isinstance(parent, (exp.In, exp.From, exp.Join)):
                replacement = _ordered_decimal(node.copy())
        elif isinstance(node, (exp.Greatest, exp.Least)) and (is_dec(node) or id(node) in approximate):
            replacement = _dec_call(
                "greatest" if isinstance(node, exp.Greatest) else "least",
                exp.Literal.number(int(bool(node.args.get("ignore_nulls")))),
                *(_exact(arg) for arg in (node.this, *node.expressions)),
            )
            replacement = (_numeric_cast(replacement, "float8") if id(node) in approximate
                           else _ordered_decimal(replacement))
        elif isinstance(node, _VALUE_WINDOWS) and is_dec(node):
            node.set("this", _exact(node.this))
            if node.args.get("default") is not None:
                node.set("default", _exact(node.args["default"]))
        elif isinstance(node, (exp.Sum, exp.Avg)) and is_dec(node):
            replacement = _dec_call("sum" if isinstance(node, exp.Sum) else "avg", node.this)
            # A window or FILTER clause belongs to the call; the ordering wraps them.
            if not isinstance(node.parent, (exp.Window, exp.Filter)):
                replacement = _ordered_decimal(replacement)
        elif isinstance(node, (exp.Min, exp.Max)) and is_dec(node):
            # SQLite's native extrema compare their operands correctly, but
            # their text result loses the semantic collation for any enclosing
            # ORDER BY, DISTINCT, or aggregate. Reattach it to the value.
            if not isinstance(node.parent, (exp.Window, exp.Filter)):
                replacement = _ordered_decimal(node.copy())
        elif isinstance(node, (exp.Window, exp.Filter)) and is_dec(node):
            if not isinstance(node.parent, (exp.Window, exp.Filter)):
                replacement = _ordered_decimal(node.copy())
        elif isinstance(node, exp.Cast) and _cast_target_kind(node.to) == "text":
            # SQLite otherwise inherits the source column's decimal/instant
            # collation through CAST. The requested value is ordinary text.
            replacement = exp.Collate(this=node.copy(), expression=exp.Var(this="BINARY"))
        elif isinstance(node, exp.Cast) and is_dec(node):
            params = [p for p in node.to.expressions or [] if isinstance(p, exp.DataTypeParam)]
            if params:
                # NUMERIC(p) has scale 0, as in PostgreSQL.
                scale = params[1].this if len(params) >= 2 else exp.Literal.number(0)
                replacement = _ordered_decimal(_dec_call(
                    "typmod", _exact(node.this), _exact(params[0].this), _exact(scale),
                ))
            else:
                replacement = _ordered_decimal(_dec_call("cast", _exact(node.this)))
        elif isinstance(node, (exp.Coalesce, exp.Nullif, exp.Case)) and is_dec(node):
            for key in ("this", "expression", "default"):
                if not isinstance(node, exp.Case) or key == "default":
                    value = node.args.get(key)
                    if isinstance(value, exp.Expression):
                        node.set(key, _exact(value))
            if node.expressions:
                node.set("expressions", [_exact(a) for a in node.expressions])
            for branch in node.args.get("ifs") or []:
                branch.set("true", _exact(branch.args.get("true")))
            replacement = _ordered_decimal(_dec_call("cast", node.copy()))
        elif isinstance(node, (exp.EQ, exp.NEQ, exp.LT, exp.LTE, exp.GT, exp.GTE)) and (
            is_dec(node.this) or is_dec(node.expression)
            or (isinstance(node.this, exp.Tuple) and any(is_dec(x) for x in node.this.expressions))
            or (isinstance(node.expression, exp.Tuple) and any(is_dec(x) for x in node.expression.expressions))
        ):
            if isinstance(node.this, exp.Tuple) and isinstance(node.expression, exp.Tuple):
                left, right = node.this.expressions, node.expression.expressions
                if len(left) == len(right) and left:
                    def scalar_cmp(op, a, b):
                        if id(a) in dec or id(b) in dec:
                            return compare(op(), a.copy(), b.copy())
                        return op(this=a.copy(), expression=b.copy())
                    if isinstance(node, (exp.EQ, exp.NEQ)):
                        terms = [scalar_cmp(exp.EQ, a, b) for a, b in zip(left, right)]
                        eq = terms[0]
                        for term in terms[1:]:
                            eq = exp.And(this=eq, expression=term)
                        replacement = exp.Not(this=exp.Paren(this=eq)) if isinstance(node, exp.NEQ) else exp.Paren(this=eq)
                    elif isinstance(node, (exp.GT, exp.GTE, exp.LT, exp.LTE)):
                        strict = exp.GT if isinstance(node, (exp.GT, exp.GTE)) else exp.LT
                        inclusive = isinstance(node, (exp.GTE, exp.LTE))
                        alternatives = []
                        prefix = []
                        for i, (a, b) in enumerate(zip(left, right)):
                            cmp = strict if i < len(left) - 1 or not inclusive else (exp.GTE if strict is exp.GT else exp.LTE)
                            term = scalar_cmp(cmp, a, b)
                            for prior in prefix:
                                term = exp.And(this=prior.copy(), expression=term)
                            alternatives.append(term)
                            prefix.append(scalar_cmp(exp.EQ, a, b))
                        term = alternatives[0]
                        for alt in alternatives[1:]:
                            term = exp.Or(this=term, expression=alt)
                        replacement = exp.Paren(this=term)
            if replacement is None:
                replacement = compare(node, node.this, node.expression)
        elif isinstance(node, (exp.NullSafeEQ, exp.NullSafeNEQ)) and (
            isinstance(node.this, exp.Tuple) and isinstance(node.expression, exp.Tuple)
            and len(node.this.expressions) == len(node.expression.expressions)
        ):
            terms = [
                exp.EQ(
                    this=_dec_call("same", _exact(a.copy()), _exact(b.copy())),
                    expression=exp.Literal.number(1),
                ) if is_dec(a) or is_dec(b)
                else exp.NullSafeEQ(this=a.copy(), expression=b.copy())
                for a, b in zip(node.this.expressions, node.expression.expressions)
            ]
            if terms:
                conjunction = terms[0]
                for term in terms[1:]:
                    conjunction = exp.And(this=conjunction, expression=term)
                replacement = (
                    exp.Not(this=exp.Paren(this=conjunction))
                    if isinstance(node, exp.NullSafeNEQ)
                    else conjunction
                )
        elif isinstance(node, (exp.NullSafeEQ, exp.NullSafeNEQ)) and (
            is_dec(node.this) or is_dec(node.expression)
        ):
            replacement = exp.EQ(
                this=_dec_call("same", _exact(node.this), _exact(node.expression)),
                expression=exp.Literal.number(1 if isinstance(node, exp.NullSafeEQ) else 0),
            )
        elif (isinstance(node, exp.Between) and isinstance(node.this, exp.Tuple)
              and isinstance(node.args.get("low"), exp.Tuple)
              and isinstance(node.args.get("high"), exp.Tuple)
              and len(node.this.expressions) == len(node.args["low"].expressions)
              and len(node.this.expressions) == len(node.args["high"].expressions)
              and any(is_dec(value) for value in node.this.expressions)):
            # Keep native row BETWEEN for lexicographic three-valued semantics,
            # but make RHS exact numeric components compare under Decimal rules.
            low = list(node.args["low"].expressions)
            high = list(node.args["high"].expressions)
            for i, value in enumerate(node.this.expressions):
                if is_dec(value):
                    for values in (low, high):
                        values[i] = _ordered_decimal(
                            _dec_call("cast", _exact(values[i].copy()))
                        )
            node.args["low"].set("expressions", low)
            node.args["high"].set("expressions", high)
            continue
        elif isinstance(node, exp.Between) and (
            is_dec(node.this) or is_dec(node.args.get("low")) or is_dec(node.args.get("high"))
        ):
            replacement = exp.Paren(this=exp.And(
                this=compare(exp.GTE(), node.this.copy(), node.args["low"]),
                expression=compare(exp.LTE(), node.this.copy(), node.args["high"]),
            ))
        elif (
            isinstance(node, exp.In) and node.expressions and not node.args.get("query")
            and (is_dec(node.this) or any(is_dec(item) for item in node.expressions)
                 or (isinstance(node.this, exp.Tuple) and any(is_dec(x) for x in node.this.expressions)))
        ):
            if isinstance(node.this, exp.Tuple):
                matches = []
                for item in node.expressions:
                    if isinstance(item, exp.Tuple) and len(item.expressions) == len(node.this.expressions):
                        parts = [compare(exp.EQ(), a.copy(), b.copy()) if id(a) in dec or id(b) in dec
                                 else exp.EQ(this=a.copy(), expression=b.copy())
                                 for a, b in zip(node.this.expressions, item.expressions)]
                        term = parts[0]
                        for part in parts[1:]:
                            term = exp.And(this=term, expression=part)
                        matches.append(exp.Paren(this=term))
            else:
                matches = [compare(exp.EQ(), node.this.copy(), item) for item in node.expressions]
            if not matches:
                continue
            condition = matches[0]
            for match in matches[1:]:
                condition = exp.Or(this=condition, expression=match)
            replacement = exp.Paren(this=condition)
        elif (isinstance(node, exp.In) and isinstance(node.this, exp.Tuple)
              and isinstance(node.args.get("query"), exp.Subquery)
              and any(is_dec(x) for x in node.this.expressions)):
            # Keep native row-valued IN/NOT IN so SQLite preserves SQL
            # TRUE/FALSE/UNKNOWN and empty-RHS semantics. Normalize only the
            # exact numeric RHS positions to the same Decimal representation
            # and collation as the already-lowered LHS.
            query = node.args["query"].copy()
            selects = [query.this] if isinstance(query.this, exp.Select) else list(query.find_all(exp.Select))
            width = len(node.this.expressions)
            if selects and all(len(select.expressions) == width for select in selects):
                for select in selects:
                    projections = list(select.expressions)
                    for i, value in enumerate(node.this.expressions):
                        if is_dec(value):
                            projection = projections[i]
                            alias = projection.alias if isinstance(projection, exp.Alias) else None
                            expression = _ordered_decimal(
                                _dec_call("cast", _exact(_unwrap_expr(projection).copy()))
                            )
                            projections[i] = exp.alias_(expression, alias, copy=False) if alias else expression
                    select.set("expressions", projections)
                node.set("query", query)
                continue
        if replacement is not None:
            if is_dec(node):
                dec.add(id(replacement))
            node.replace(replacement)


def _sqlite_column(name: str, kind: str) -> exp.ColumnDef:
    """``"<name>" <type> [COLLATE <collation>]`` for one KPI table column."""
    type_name, collation = _SQLITE_TYPE_BY_KIND[kind]
    constraints = (
        [exp.ColumnConstraint(kind=exp.CollateColumnConstraint(this=exp.Var(this=collation)))]
        if collation else None
    )
    return exp.ColumnDef(
        this=exp.Identifier(this=name, quoted=True),
        kind=exp.DataType.build(type_name, dialect="sqlite"),
        constraints=constraints,
    )


def _stored_value(kind: str, raw: object) -> object:
    if kind == "numeric":
        return _stored_decimal(raw)
    if kind == "float4":
        return _pg_float4_cast(raw)
    if kind == "float8":
        return None if raw is None else float(raw)
    if kind == "timestamp" and isinstance(raw, datetime):
        return raw.isoformat()
    return raw


def _kpi_table(node: exp.Expression) -> bool:
    return isinstance(node, exp.Table) and node.name.lower().endswith("$kpis")


def _prepare_kpi_type_context(tree: exp.Select) -> None:
    # IF/IIF are value expressions, while CASE stores its WHEN arms as If
    # records. Normalize standalone conditionals for the shared CASE typing.
    for conditional in reversed(list(tree.find_all(exp.If))):
        if isinstance(conditional.parent, exp.Case) and conditional.arg_key == "ifs":
            continue
        conditional.replace(exp.Case(
            ifs=[exp.If(this=conditional.this.copy(), true=conditional.args["true"].copy())],
            default=conditional.args["false"].copy() if conditional.args.get("false") is not None else None,
        ))
    # Keep the original qualifier when the scorecard reads the private table.
    tables = list(tree.find_all(exp.Table))
    original_names = {table.name.lower() for table in tables}
    for column in tree.find_all(exp.Column):
        if column.table.lower() in original_names:
            column.set("db", None)
            column.set("catalog", None)
    for table in tables:
        alias = table.args.get("alias") or exp.TableAlias(
            this=exp.to_identifier(table.name, quoted=True),
        )
        table.replace(exp.Table(this=exp.to_identifier(_TABLE), alias=alias))


def _normalize_kpi_statement_types(
    tree: exp.Select, col_kinds: dict[str, str], *, input_dialect: str,
) -> str | None:
    return _normalize_numeric_boundaries(tree, col_kinds) or _validate_and_normalize_kpi_types(
        tree, col_kinds, input_dialect=input_dialect,
    )


def infer_kpi_query_output_types(
    sql: str, columns_meta: list, *, input_dialect: str = "postgres",
) -> list[tuple[str, str]] | None:
    """Infer direct $KPIs SELECT result types without retrieving or executing rows.

    This is the metadata-only consumer of the same expression classifier and
    validator used by evaluate_kpi_query, including derived scorecard scopes.
    """
    try:
        statements = _parse_kpi_statements(sql, input_dialect)
    except Exception:
        return None
    if len(statements) != 1 or not isinstance(statements[0], exp.Select):
        return None
    tree = statements[0]
    if tree.find(exp.With) is not None:
        return None
    tables = list(tree.find_all(exp.Table))
    if (not tables or not all(_kpi_table(table) for table in tables)
            or len({(t.catalog, t.db, t.name.lower()) for t in tables}) != 1):
        return None
    _prepare_kpi_type_context(tree)
    names = [column.get("name") if isinstance(column, dict) else column for column in columns_meta]
    col_kinds = {
        str(name).lower(): _canonical_kpi_col_kind(meta, str(name))
        for name, meta in zip(names, columns_meta)
    }
    if _normalize_kpi_statement_types(tree, col_kinds, input_dialect=input_dialect) is not None:
        return None
    outputs = _output_targets(tree, col_kinds)
    if outputs is None:
        return None
    typed: list[tuple[str, str]] = []
    for name, targets in outputs:
        kind = _common_kind(
            col_kinds.get(target) if isinstance(target, str)
            else _expr_kind(target, col_kinds, {})
            for target in targets
        )
        if kind is None:
            return None
        typed.append((name, kind))
    return typed


def kpi_query_error_sqlstate(message: str) -> str:
    """Map evaluator numeric failures to PostgreSQL's stable SQLSTATEs."""
    return numeric_error_sqlstate(message)


_SQLITE_DETERMINISTIC = 0x800
# SQLite advertises these as deterministic even when the arguments can
# request the clock or the local time zone.
_SQLITE_CONDITIONAL_TIME_FUNCTIONS = frozenset({
    "date", "datetime", "julianday", "strftime", "time", "timediff", "unixepoch",
})
_NON_SCALAR_PROBE = "The $KPIs failure probe requires deterministic scalar expressions."


def _sqlite_probe_is_scalar(con: sqlite3.Connection, sql: str) -> bool:
    """Classify the functions the statement engine actually resolves."""
    scalars = set()
    aggregates = set()
    volatile = set(_SQLITE_CONDITIONAL_TIME_FUNCTIONS)
    for name, builtin, kind, _, arity, flags in con.execute("PRAGMA function_list"):
        if kind != "s":
            aggregates.add(name)
        elif flags & _SQLITE_DETERMINISTIC or (name == "like" and not builtin and arity in (2, 3)):
            # case_sensitive_like installs deterministic LIKE overrides without the flag.
            scalars.add(name)
        else:
            volatile.add(name)
    denied = False
    overloaded = False

    def authorize(action, _first, name, _db, _trigger):
        nonlocal denied, overloaded
        if action == sqlite3.SQLITE_FUNCTION:
            if name not in scalars or name in volatile:
                denied = True
                return sqlite3.SQLITE_DENY
            overloaded |= name in aggregates
        return sqlite3.SQLITE_OK

    con.set_authorizer(authorize)
    try:
        with closing(con.execute(f"EXPLAIN {sql}")) as instructions:
            # The authorizer reports names without arity. Inspect the compiled
            # operation when a name such as MAX has both kinds of overload.
            return not overloaded or not any(row[1].startswith("Agg") for row in instructions)
    except sqlite3.DatabaseError:
        if denied:
            return False
        raise
    finally:
        con.set_authorizer(None)


def _is_kpi_probe_scalar(expression: exp.Expression) -> bool:
    # SQLite checks function admission when it prepares the contextual probe.
    return not any(
        isinstance(node, (exp.Query, exp.Window, exp.AggFunc, exp.Star, exp.Dot, exp.Var))
        or (isinstance(node, exp.Identifier) and not isinstance(node.parent, exp.Column))
        for node in expression.walk()
    )


def _depends_only_on_kpi_name(expression: exp.Expression) -> bool:
    if not _is_kpi_probe_scalar(expression):
        return False
    for column in expression.find_all(exp.Column):
        if (not column.name.isascii() or not column.table.isascii()
                or column.args.get("db") or column.args.get("catalog")):
            return False
        targets = _resolve_column(column, _KPI_COLUMN_TYPES, local_source_only=True)
        if targets == ["kpi_name"]:
            continue
        if not (
            targets and len(targets) == 1 and isinstance(targets[0], exp.Expression)
            and _depends_only_on_kpi_name(_unwrap_expr(targets[0]))
        ):
            return False
    return True


def _kpi_predicate_terms(predicate: exp.Expression) -> list[exp.Expression]:
    predicates = []
    pending = [predicate]
    while pending:
        term = _unwrap_expr(pending.pop())
        if isinstance(term, exp.And):
            pending.extend((term.expression, term.this))
            continue
        # A known conjunct can reject a row even when another conjunct
        # needs its failed value. An OR needs all of its operands to be known.
        if _is_kpi_probe_scalar(term):
            predicates.append(term)
    return predicates


def _kpi_local_column(column: exp.Column, qualifier: str, unqualified: set[str] | None) -> bool:
    if column.table:
        return column.table.lower() == qualifier
    return unqualified is None or column.name.lower() in unqualified


def _kpi_combine_truths(
    left: set[bool | None], right: set[bool | None], *, decisive: bool,
) -> set[bool | None]:
    """SQL AND decides on FALSE, and OR decides on TRUE."""
    return {
        decisive if decisive in (a, b) else None if None in (a, b) else not decisive
        for a in left for b in right
    }


_KPI_COMPARISON_OPERATORS = {
    exp.EQ: operator.eq, exp.NEQ: operator.eq,
    exp.NullSafeEQ: operator.eq, exp.NullSafeNEQ: operator.eq,
    exp.LT: operator.lt, exp.LTE: operator.le, exp.GT: operator.gt, exp.GTE: operator.ge,
}


def _kpi_comparison_truths(
    left: exp.Expression, right: exp.Expression,
    truths: Callable[[exp.Expression], set[bool | None]], *,
    compare: Callable[[bool, bool], bool] = operator.eq,
    null_safe: bool = False,
) -> set[bool | None]:
    left, right = _unwrap_expr(left), _unwrap_expr(right)
    ordered = compare is not operator.eq
    if isinstance(left, exp.Tuple) and isinstance(right, exp.Tuple):
        if left.expressions and len(left.expressions) == len(right.expressions):
            pairs = zip(left.expressions, right.expressions)
            if ordered:
                strict = operator.lt if compare in (operator.lt, operator.le) else operator.gt
                # Compare a later pair only if every earlier pair is equal.
                result = set()
                for a, b in pairs:
                    equal = _kpi_comparison_truths(a, b, truths)
                    if None in equal:
                        result.add(None)
                    if False in equal:
                        result.update(_kpi_comparison_truths(
                            a, b, truths, compare=strict,
                        ) - {None})
                    if True not in equal:
                        return result
                return result | {compare(False, False)}
            result = {True}
            for a, b in pairs:
                result = _kpi_combine_truths(
                    result, _kpi_comparison_truths(a, b, truths, null_safe=null_safe),
                    decisive=False,
                )
            return result
    elif not isinstance(left, exp.Tuple) and not isinstance(right, exp.Tuple):
        left_values, right_values = truths(left), truths(right)
        if ordered and ({True, False} <= left_values or {True, False} <= right_values):
            # An unknown scalar can lie outside the Boolean ordering domain.
            if left_values == {None} or right_values == {None}:
                return {None}
            if None in left_values or None in right_values:
                return {True, False, None}
            return {True, False}
        return {
            compare(a, b) if null_safe or (a is not None and b is not None) else None
            for a in left_values for b in right_values
        }
    return {True, False} if null_safe else {True, False, None}


def _kpi_predicate_truths(
    term: exp.Expression, column_is_null: Callable[[exp.Column], bool],
    truths: Callable[[exp.Expression], set[bool | None]],
) -> set[bool | None]:
    """Overapproximate evaluator truth values for every binding of the other inputs."""
    if isinstance(term, exp.Boolean):
        return {term.this}
    if isinstance(term, exp.Null):
        return {None}
    if isinstance(term, exp.Literal):
        return {True, False}
    if (
        isinstance(term, exp.Column) and not (term.args.get("db") or term.args.get("catalog"))
        and column_is_null(term)
    ):
        return {None}
    if isinstance(term, exp.Not):
        return {None if value is None else not value for value in truths(term.this)}
    if isinstance(term, (exp.And, exp.Or)):
        return _kpi_combine_truths(truths(term.this), truths(term.expression), decisive=isinstance(term, exp.Or))
    if isinstance(term, exp.Coalesce):
        result = set()
        for arg in term.iter_expressions():
            possible = truths(arg)
            result.update(possible - {None})
            if None not in possible:
                return result
        return result | {None}
    if isinstance(term, (exp.Case, exp.If)):
        branches = (term,) if isinstance(term, exp.If) else term.args.get("ifs", ())
        default = term.args.get("false" if isinstance(term, exp.If) else "default")
        result = set()
        for branch in branches:
            condition = (
                _kpi_comparison_truths(term.this, branch.this, truths)
                if isinstance(term, exp.Case) and term.this is not None
                else truths(branch.this)
            )
            if True in condition:
                result.update(truths(branch.args["true"]))
            if condition == {True}:
                return result
        return result | (truths(default) if default is not None else {None})
    if (compare := _KPI_COMPARISON_OPERATORS.get(type(term))) is not None:
        null_safe = isinstance(term, (exp.NullSafeEQ, exp.NullSafeNEQ))
        possible = _kpi_comparison_truths(
            term.this, term.expression, truths, compare=compare, null_safe=null_safe,
        )
        if isinstance(term, (exp.NEQ, exp.NullSafeNEQ)):
            return {None if value is None else not value for value in possible}
        return possible
    if isinstance(term, (exp.Like, exp.ILike)):
        if truths(term.this) == {None} or truths(term.expression) == {None}:
            return {None}
        return {True, False, None}
    if isinstance(term, exp.Escape) and isinstance(_unwrap_expr(term.this), (exp.Like, exp.ILike)):
        return {None} if truths(term.expression) == {None} else truths(term.this) | {None}
    if isinstance(term, exp.Between):
        low, high = term.args["low"], term.args["high"]

        def between(lower, upper):
            return _kpi_combine_truths(
                _kpi_comparison_truths(term.this, lower, truths, compare=operator.ge),
                _kpi_comparison_truths(term.this, upper, truths, compare=operator.le),
                decisive=False,
            )

        result = between(low, high)
        return _kpi_combine_truths(result, between(high, low), decisive=True) if term.args.get("symmetric") else result
    if isinstance(term, exp.In) and term.expressions:
        result = {False}
        for item in term.expressions:
            result = _kpi_combine_truths(
                result, _kpi_comparison_truths(term.this, item, truths), decisive=True,
            )
        return result
    if isinstance(term, exp.Is):
        left, right = _unwrap_expr(term.this), _unwrap_expr(term.expression)
        if isinstance(right, (exp.Boolean, exp.Null)):
            target = right.this
            return {value is target for value in truths(left)}
        return {True, False}
    if isinstance(term, exp.Nullif):
        first = truths(term.this)
        if all(_expr_kind(operand, _KPI_COLUMN_TYPES, {}) == "boolean"
               for operand in (term.this, term.expression)):
            # A NULL right operand leaves the left operand unchanged.
            second = truths(term.expression)
            return {
                None if left is right else left
                for left in first for right in second
            }
        equal = _kpi_comparison_truths(term.this, term.expression, truths)
        result = first if False in equal or None in equal else set()
        return result | {None} if True in equal or None in first else result
    if isinstance(term, exp.Cast) and truths(term.this) == {None}:
        return {None}
    if (
        _is_utc_call(term) or type(term) in _DEC_OP_BY_NODE or isinstance(
            term, (exp.DPipe, exp.Length, exp.Lower, exp.Upper, exp.Round, exp.Trim, exp.Substring, exp.Replace),
        )
    ) and any(truths(arg) == {None} for arg in term.iter_expressions()):
        return {None}
    # Scalar values and unsupported expressions may have any truth value.
    return {True, False, None}


def _kpi_term_rejects_nulls(
    term: exp.Expression, column_is_null: Callable[[exp.Column], bool],
) -> bool:
    """Prove a type-normalized term cannot be TRUE after null extension."""
    possible: dict[int, set[bool | None]] = {}

    def truths(node: exp.Expression) -> set[bool | None]:
        node = _unwrap_expr(node)
        key = id(node)
        if key not in possible:
            possible[key] = _kpi_predicate_truths(node, column_is_null, truths)
        return possible[key]

    return True not in truths(term)


def _normalized_kpi_predicates(
    tree: exp.Select, *, input_dialect: str,
) -> dict[int, exp.Expression | None]:
    """Map original predicate identities to their evaluation-time type context."""
    normalized = tree.copy()
    for original, copied in zip(tree.find_all(exp.Where, exp.Join), normalized.find_all(exp.Where, exp.Join)):
        key = "on" if isinstance(original, exp.Join) else "this"
        if (predicate := original.args.get(key)) is not None:
            copied.meta["kpi_probe_predicate_id"] = id(predicate)
    _prepare_kpi_type_context(normalized)
    if _normalize_kpi_statement_types(normalized, _KPI_COLUMN_TYPES, input_dialect=input_dialect) is not None:
        return {}
    # Rewrites can copy clauses. Require a unique normalized counterpart.
    predicates = {}
    for clause in normalized.find_all(exp.Where, exp.Join):
        if (predicate_id := clause.meta.get("kpi_probe_predicate_id")) is not None:
            key = "on" if isinstance(clause, exp.Join) else "this"
            predicates[predicate_id] = None if predicate_id in predicates else clause.args.get(key)
    return predicates


def _transparent_kpi_columns(
    select: exp.Select, *, input_dialect: str,
) -> set[str] | None:
    """Resolve the columns an enclosing filter can read through a row-local projection."""
    source = select.parent
    if (
        not isinstance(source, exp.Subquery)
        or not isinstance(source.parent, (exp.From, exp.Join))
        or any(value for key, value in select.args.items() if key not in {"from_", "expressions", "where"})
        or any(
            any(not identifier.name.isascii() for identifier in projection.find_all(exp.Identifier))
            or (
                any(any(star.args.values()) for star in projection.find_all(exp.Star))
                if _is_star(projection) else not _is_kpi_probe_scalar(_unwrap_expr(projection))
            )
            for projection in select.expressions
        )
    ):
        return None
    declared = _source_targets(source, _KPI_COLUMN_TYPES)
    if not declared:
        return None
    # Compare with the execution engine's derived column names. SQLite renames
    # duplicate outputs (including collisions with explicitly suffixed names).
    # A guessed binding must never turn a failed KPI into an absent row.
    layout = source.copy()
    for inner in layout.find_all(exp.Select):
        inner.set("where", None)
    probe = exp.select("*").from_(layout, copy=False).limit(0, copy=False)
    resolved, _, error = _evaluate_kpi_select(
        probe, list(_KPI_COLUMN_TYPES), [], input_dialect=input_dialect, scalar_probe=True,
    )
    names = [name.lower() for name in resolved]
    if error is not None or names != [name for name, _ in declared]:
        return None
    return set(names)


def _kpi_input_restrictions(
    select: exp.Select, source: exp.Expression,
) -> tuple[list[exp.Expression], bool]:
    """Return safe ON restrictions and whether the input can be null-extended."""
    restrictions = []
    reached = source.parent is select.args.get("from_")
    nullable = False
    for join in select.args.get("joins") or []:
        side = join.args.get("side")
        on = join.args.get("on")
        if join.this is source:
            reached = True
            if on is not None and side in (None, "LEFT"):
                restrictions.append(on)
            nullable = side in ("LEFT", "FULL")
        elif reached:
            if on is not None and not nullable and side in (None, "RIGHT"):
                restrictions.append(on)
            nullable |= side in ("RIGHT", "FULL")
    return restrictions, nullable


def required_kpi_names(
    sql: str, names: set[str], *, input_dialect: str = "postgres",
) -> set[str]:
    """Keep a failed name unless every read proves it is filtered out.

    Only the deployed name is known for a failed row. Evaluate predicates
    over that name using the same SQL semantics as the scorecard. Follow
    filters through row-local projections and apply join restrictions to
    each read independently, respecting the joins' null-extension boundaries.
    """
    if not names:
        return names
    try:
        statements = _parse_kpi_statements(sql, input_dialect)
    except Exception:
        return names
    if len(statements) != 1 or not isinstance(statements[0], exp.Select):
        return names
    tree = statements[0]
    tables = list(tree.find_all(exp.Table))
    if (not tables or tree.find(exp.With) is not None or not all(_kpi_table(t) for t in tables)
            or len({(t.catalog, t.db, t.name.lower()) for t in tables}) != 1):
        return names
    # SQLite's private row identifiers and insert bookkeeping can change even
    # for surviving KPI rows when a row is omitted from the input.
    if any(column.name.lower() in {"rowid", "_rowid_", "oid"} for column in tree.find_all(exp.Column)) or any(
        node.name.lower() in {"last_insert_rowid", "changes", "total_changes"}
        for node in tree.find_all(exp.Anonymous)
    ):
        return names

    normalized_predicates = (
        _normalized_kpi_predicates(tree, input_dialect=input_dialect)
        if any(join.args.get("side") for join in tree.find_all(exp.Join)) else {}
    )

    def null_rejection_terms(predicate: exp.Expression) -> list[exp.Expression]:
        normalized = normalized_predicates.get(id(predicate))
        return _kpi_predicate_terms(normalized) if normalized is not None else []

    projection_columns: dict[int, set[str] | None] = {}

    def source_columns(source: exp.Expression) -> set[str] | None:
        if isinstance(source, exp.Table):
            return set(_KPI_COLUMN_TYPES)
        if not isinstance(source, exp.Subquery) or not isinstance(source.this, exp.Select):
            return None
        if id(source) not in projection_columns:
            projection_columns[id(source)] = _transparent_kpi_columns(
                source.this, input_dialect=input_dialect,
            )
        return projection_columns[id(source)]

    def column_source(column: exp.Column, sources: list[exp.Expression]) -> exp.Expression | None:
        if (
            not column.name.isascii() or not column.table.isascii()
            or column.args.get("db") or column.args.get("catalog")
        ):
            return None
        if column.table:
            matches = [item for item in sources if item.alias_or_name.lower() == column.table.lower()]
        else:
            layouts = [source_columns(item) for item in sources]
            if any(layout is None for layout in layouts):
                return None
            matches = [item for item, layout in zip(sources, layouts) if column.name.lower() in layout]
        return matches[0] if len(matches) == 1 else None

    def name_origin(column: exp.Expression, sources: list[exp.Expression]) -> int | None:
        """Bind an unchanged KPI name through a verified row-local layout."""
        column = _unwrap_expr(column)
        if not isinstance(column, exp.Column):
            return None
        item = column_source(column, sources)
        key = column.name.lower()
        if item is None or key not in (source_columns(item) or set()):
            return None
        if isinstance(item, exp.Table):
            return id(item) if key == "kpi_name" else None
        # Layout verification admits only single-input SELECTs. Follow only
        # passthrough columns, since a cast, collation or function can change
        # what equality says about the original KPI name.
        inner_sources = _select_sources(item.this)
        for projection in item.this.expressions:
            if not _is_star(projection) and projection.alias_or_name.lower() == key:
                return name_origin(projection, inner_sources)
        # A star carries the visible column name into the next scope. The
        # expression that defines that name can belong to a deeper SELECT.
        return name_origin(exp.column(key), inner_sources)

    def mandatory_on_predicates(
        joins: list[exp.Join], sources: list[exp.Expression], where: exp.Where | None,
    ) -> list[tuple[exp.Expression, list[exp.Expression]]]:
        """Find ON clauses required on every surviving row."""
        terms: list[exp.Expression] = []
        column_sources: dict[int, int] = {}
        source_indexes = {id(item): i for i, item in enumerate(sources)}
        has_outer_joins = any(join.args.get("side") for join in joins)

        def add_terms(predicate: exp.Expression, scope: list[exp.Expression]) -> None:
            conjuncts = null_rejection_terms(predicate)
            terms.extend(conjuncts)
            for term in conjuncts:
                for column in term.find_all(exp.Column):
                    item = column_source(column, scope)
                    if item is not None:
                        column_sources[id(column)] = source_indexes[id(item)]

        def rejects_extension(null_extended: range) -> bool:
            # An unresolved column has no index and may belong to a preserved input.
            return any(
                _kpi_term_rejects_nulls(term, lambda column: column_sources.get(id(column)) in null_extended)
                for term in terms
            )

        if has_outer_joins and where is not None:
            add_terms(where.this, sources)
        predicates = []
        for index, join in reversed(list(enumerate(joins, start=1))):
            side = join.args.get("side")
            if side in ("RIGHT", "FULL") and not rejects_extension(range(index)):
                # An unmatched right row bypasses this ON and null-extends
                # the entire earlier join prefix, including its ON predicates.
                break
            if side in ("LEFT", "FULL") and not rejects_extension(range(index, index + 1)):
                continue
            if (on := join.args.get("on")) is not None:
                scope = sources[:index + 1]
                predicates.append((on, scope))
                if has_outer_joins:
                    # This ON can now reject null extensions of earlier joins.
                    add_terms(on, scope)
        return predicates

    # Carry the deployed name through the probe without changing the
    # projection expressions or their SQLite affinity and type context.
    identifiers = {identifier.name.lower() for identifier in tree.find_all(exp.Identifier)}
    probe_name = "_kpi_probe_name"
    while probe_name in identifiers:
        probe_name += "_"

    required_by_table: dict[int, set[str]] = {}
    name_peers: dict[int, set[int]] = {id(table): set() for table in tables}
    checked_selects: set[int] = set()
    probe_rows = [{"kpi_name": name} for name in names]
    for table in tables:
        if any(
            value for key, value in table.args.items()
            if key not in {"this", "catalog", "db", "alias"}
        ):
            return names
        source = table
        probe_source = table.copy()
        name_column = "kpi_name"
        has_restrictions = False
        predicates: list[exp.Expression] = []
        while isinstance(source.parent, (exp.From, exp.Join)):
            select = source.parent.parent
            if not isinstance(select, exp.Select):
                break
            joins = select.args.get("joins") or []
            sources = _select_sources(select)
            aliases = [item.alias_or_name for item in sources]
            if (
                any(name and not name.isascii() for name in aliases)
                or len({name.lower() for name in aliases}) != len(aliases)
                or any(item.args.get("alias") and item.args["alias"].columns for item in sources)
                or any(
                    join.args.get("kind") not in (None, "INNER", "CROSS", "OUTER")
                    or join.args.get("side") not in (None, "LEFT", "RIGHT", "FULL")
                    or any(value for key, value in join.args.items() if key not in {"this", "on", "kind", "side"})
                    for join in joins
                )
            ):
                break
            where = select.args.get("where")
            if id(select) not in checked_selects and joins:
                checked_selects.add(id(select))
                equality_predicates = mandatory_on_predicates(joins, sources, where)
                if where is not None:
                    equality_predicates.append((where.this, sources))
                for predicate, predicate_sources in equality_predicates:
                    for term in _kpi_predicate_terms(predicate):
                        if not isinstance(term, exp.EQ):
                            continue
                        left = name_origin(term.this, predicate_sources)
                        right = name_origin(term.expression, predicate_sources)
                        if left is None or right is None or left == right:
                            continue
                        # Ordinary equality between bound columns also rejects
                        # a NULL from either input's earlier outer joins.
                        name_peers[left].add(right)
                        name_peers[right].add(left)
            restrictions, nullable = _kpi_input_restrictions(select, source)
            if where is not None:
                restrictions.append(where.this)
            unqualified = None
            if joins and any(
                not column.table for restriction in restrictions
                for column in restriction.find_all(exp.Column)
            ):
                # Bare names are usable only when all sibling namespaces are
                # known and the column belongs uniquely to this reference.
                siblings = [source_columns(item) for item in sources if item is not source]
                unqualified = (
                    (source_columns(source) or set()).difference(*siblings)
                    if all(columns is not None for columns in siblings) else set()
                )
            elif joins:
                unqualified = set()
            qualifier = source.alias_or_name.lower()

            def column_is_local(column: exp.Column) -> bool:
                return _kpi_local_column(column, qualifier, unqualified)

            for restriction in restrictions:
                terms = _kpi_predicate_terms(restriction)
                local = [
                    term for term in terms
                    if all(column_is_local(column) for column in term.find_all(exp.Column))
                ]
                name_terms = [term for term in local if _depends_only_on_kpi_name(term)]
                if not name_terms:
                    continue
                check_nulls = nullable and where is not None and restriction is where.this
                # An inadmissible function in one conjunct must not prevent a
                # different, deterministic conjunct from ruling out the row.
                admitted = []
                for term in local if check_nulls else name_terms:
                    if term.find(exp.Func) is not None:
                        check = exp.select("1").from_(probe_source).where(term).limit(0)
                        _, _, error = _evaluate_kpi_select(
                            check, list(_KPI_COLUMN_TYPES), [],
                            input_dialect=input_dialect, scalar_probe=True,
                        )
                        if error == _NON_SCALAR_PROBE:
                            continue
                    admitted.append(term)
                if check_nulls and admitted and not any(
                    _kpi_term_rejects_nulls(term, column_is_local)
                    for term in null_rejection_terms(restriction)
                    if any(not column_is_local(column) for column in term.find_all(exp.Column))
                ):
                    # Null-extend the projection itself. Nulling its inputs
                    # would give the wrong answer for e.g. COALESCE outputs.
                    null_probe = (
                        exp.select("1").from_(exp.select("1").subquery())
                        .join(probe_source, on=exp.false(), join_type="LEFT")
                        .where(exp.and_(*admitted))
                    )
                    _, null_rows, error = _evaluate_kpi_select(
                        null_probe, list(_KPI_COLUMN_TYPES), [],
                        input_dialect=input_dialect, scalar_probe=True,
                    )
                    if error is not None or null_rows:
                        continue
                predicates.extend(term.copy() for term in admitted if term in name_terms)
            has_restrictions |= bool(predicates)
            enclosing_source = select.parent
            if not isinstance(enclosing_source, exp.Subquery) or source_columns(enclosing_source) is None:
                break
            projections = [projection.copy() for projection in select.expressions]
            if name_column != probe_name or not any(_is_star(projection) for projection in projections):
                projections.append(exp.alias_(exp.column(name_column), probe_name))
            layer = exp.select(*projections, copy=False).from_(probe_source, copy=False)
            if predicates:
                layer.where(exp.and_(*predicates, copy=False), copy=False)
            alias = enclosing_source.args.get("alias")
            probe_source = exp.Subquery(this=layer, alias=alias.copy() if alias is not None else None)
            source = enclosing_source
            name_column = probe_name
            predicates = []
        if not has_restrictions:
            required_by_table[id(table)] = names
            continue
        probe = exp.select(name_column).from_(probe_source, copy=False)
        if predicates:
            probe.where(exp.and_(*predicates, copy=False), copy=False)
        _, rows, error = _evaluate_kpi_select(
            probe, list(_KPI_COLUMN_TYPES), probe_rows, input_dialect=input_dialect, scalar_probe=True,
        )
        if error is not None:
            return names
        required_by_table[id(table)] = {row[0] for row in rows}

    # Every surviving tuple has the same text name on both sides of a
    # mandatory bound equality. A name excluded on any linked read is
    # therefore also excluded on its peers.
    required_names: set[str] = set()
    unvisited = set(required_by_table)
    while unvisited:
        pending = [unvisited.pop()]
        component_names = names.copy()
        while pending:
            current = pending.pop()
            component_names.intersection_update(required_by_table[current])
            peers = name_peers[current] & unvisited
            unvisited.difference_update(peers)
            pending.extend(peers)
        required_names.update(component_names)
        if required_names == names:
            break
    return required_names


def evaluate_kpi_query(
    sql: str, columns_meta: list, rows_data: list, *, input_dialect: str = "postgres",
) -> tuple[list, list, str | None]:
    """Return ``(columns_meta, rows, error)`` for *sql* over the KPI rows.

    Name-only input columns keep name-only output. Typed input columns retain
    their metadata while the type is unchanged; derived outputs carry the
    expression's type rather than inheriting metadata by name.
    """
    try:
        statements = _parse_kpi_statements(sql, input_dialect)
    except Exception:
        return columns_meta, [], (
            "Could not parse $KPIs query for filtering; "
            "simplify the WHERE clause or remove it."
        )
    if len(statements) != 1 or not isinstance(statements[0], exp.Select):
        return columns_meta, [], "A $KPIs query must be a single SELECT over the scorecard rows."
    return _evaluate_kpi_select(statements[0], columns_meta, rows_data, input_dialect=input_dialect)


def _evaluate_kpi_select(
    tree: exp.Select, columns_meta: list, rows_data: list, *, input_dialect: str,
    scalar_probe: bool = False,
) -> tuple[list, list, str | None]:
    names = [c.get("name") if isinstance(c, dict) else c for c in columns_meta]
    meta_by_name = {str(n).lower(): c for n, c in zip(names, columns_meta)}
    if tree.find(exp.With) is not None:
        # A CTE could take the private relation's name and replace the rows.
        return columns_meta, [], "A $KPIs query cannot define a WITH clause."
    tables = list(tree.find_all(exp.Table))
    if (not tables or not all(_kpi_table(t) for t in tables)
            or len({(t.catalog, t.db, t.name.lower()) for t in tables}) != 1):
        return columns_meta, [], (
            "A query on a $KPIs table can read only that table; "
            "query the model table for anything else."
        )
    _prepare_kpi_type_context(tree)
    computed = {
        p.alias_or_name.lower() for p in tree.expressions
        if not isinstance(p, (exp.Column, exp.Star))
        and not (isinstance(p, exp.Alias) and isinstance(p.this, exp.Column))
    }
    col_kinds = {
        str(n).lower(): _canonical_kpi_col_kind(c, str(n))
        for n, c in zip(names, columns_meta)
    }
    type_error = _normalize_kpi_statement_types(
        tree, col_kinds, input_dialect=input_dialect,
    )
    if type_error is not None:
        return columns_meta, [], type_error

    dec = _exact_decimal_nodes(tree, col_kinds)
    decimal_error = _validate_exact_decimals(tree, dec)
    if decimal_error is not None:
        return columns_meta, [], decimal_error
    # Which output positions hold exact decimals, read before the rewrite.
    out_columns = _output_targets(tree, col_kinds)
    out_kinds = None if out_columns is None else [
        _common_kind(col_kinds.get(t) if isinstance(t, str) else _expr_kind(t, col_kinds, {}) for t in targets)
        for _, targets in out_columns
    ]
    approximate = {
        id(node) for node in tree.walk()
        if _expr_kind(node, col_kinds, {}) in {"float4", "float8"}
    }
    # Decimal lowering replaces typed casts with scalar calls. Preserve the
    # owner's resolved types so later operator lowering keeps that distinction.
    for node in tree.walk():
        kind = _expr_kind(node, col_kinds, {})
        if kind is not None:
            node.meta["kpi_kind"] = kind
    _lower_simple_case_comparisons(tree, col_kinds)
    _lower_exact_decimals(tree, dec, approximate)
    _lower_integer_operations(tree, col_kinds)
    _lower_float4_operations(tree, col_kinds)
    _lower_pg_casts(tree)

    from shared.config.bootstrap import system_snapshot_get
    from shared.config.settings import get_settings
    from shared.source_executor import (
        SourceResultTooLargeError, _read_cursor_bounded, _ResultBudget,
    )

    settings = get_settings()
    max_steps = settings.KPI_STATEMENT_MAX_STEPS
    max_value_bytes = settings.KPI_STATEMENT_MAX_VALUE_BYTES
    # The result is read under the system row and byte caps every query uses.
    budget = _ResultBudget(
        int(system_snapshot_get("result.max_rows")),
        int(system_snapshot_get("result.max_source_bytes")),
    )
    progress = {"steps": 0}
    failures: list[str] = []
    failure_token = _NUMERIC_FAILURE.set(failures)

    def _within_budget() -> int:
        progress["steps"] += _PROGRESS_INTERVAL
        return int(progress["steps"] > max_steps)

    def _charge_replay(steps: int) -> None:
        # Python frame replay runs outside SQLite's VM progress counter.
        progress["steps"] += steps
        if progress["steps"] > max_steps:
            raise sqlite3.OperationalError("statement work budget exceeded")

    con = sqlite3.connect(":memory:")
    try:
        con.execute("PRAGMA case_sensitive_like = ON")
        con.create_function(_UTC_FN, 1, _utc_instant_text, deterministic=True)
        con.create_collation(_DECIMAL_COLLATION, _ordering(_decimal_key))
        con.create_collation(_FLOAT_COLLATION, _ordering(float))
        con.create_collation(_INSTANT_COLLATION, _ordering(_instant_key))
        for name, (nargs, op) in _DEC_SCALARS.items():
            con.create_function(f"{_DEC_PREFIX}{name}", nargs, _dec_scalar(op), deterministic=True)
        for target_kind in ("int2", "int4", "int8"):
            con.create_function(
                f"{_DEC_PREFIX}cast_{target_kind}", 1,
                lambda value, _kind=target_kind: _pg_integer_cast(_kind, value),
                deterministic=True,
            )
        con.create_function(f"{_DEC_PREFIX}cast_float4", 1, _pg_float4_cast, deterministic=True)
        for operation, nargs in (("add", 2), ("sub", 2), ("mul", 2), ("div", 2), ("mod", 2), ("neg", 1), ("abs", 1)):
            con.create_function(
                f"{_DEC_PREFIX}float4_{operation}", nargs,
                lambda *args, _op=operation: _pg_float4_operation(_op, *args),
                deterministic=True,
            )
        con.create_window_function(f"{_DEC_PREFIX}float4_sum", 1, lambda: _Float4Sum(_charge_replay))
        con.create_window_function(f"{_DEC_PREFIX}float4_avg", 1, lambda: _Float4Avg(_charge_replay))
        for kind in ("int4", "int8"):
            for operation, nargs in (
                ("add", 2), ("sub", 2), ("mul", 2), ("div", 2),
                ("mod", 2), ("neg", 1), ("abs", 1),
            ):
                con.create_function(
                    f"{_DEC_PREFIX}int_{kind}_{operation}", nargs,
                    lambda *args, _k=kind, _op=operation: _pg_integer_operation(_k, _op, *args),
                    deterministic=True,
                )
        con.create_function(f"{_DEC_PREFIX}cmp", 2, _dec_cmp, deterministic=True)
        con.create_function(f"{_DEC_PREFIX}same", 2, _dec_same, deterministic=True)
        con.create_function(f"{_DEC_PREFIX}nonzero", 1, _nonzero_divisor, deterministic=True)
        con.create_function(f"{_DEC_PREFIX}greatest", -1, lambda policy, *a: _dec_extreme(max, policy, *a), deterministic=True)
        con.create_function(f"{_DEC_PREFIX}least", -1, lambda policy, *a: _dec_extreme(min, policy, *a), deterministic=True)
        con.create_window_function(f"{_DEC_PREFIX}sum", 1, _DecSum)
        con.create_window_function(f"{_DEC_PREFIX}avg", 1, _DecAvg)
        con.create_function("LOWER", 1, lambda s: s.lower() if isinstance(s, str) else None, deterministic=True)
        con.create_function("UPPER", 1, lambda s: s.upper() if isinstance(s, str) else None, deterministic=True)
        table = exp.Table(this=exp.to_identifier(_TABLE))
        create = exp.Create(kind="TABLE", this=exp.Schema(
            this=table,
            expressions=[_sqlite_column(str(n), col_kinds[str(n).lower()]) for n in names],
        ))
        con.execute(create.sql(dialect="sqlite"))
        kinds = [col_kinds[str(n).lower()] for n in names]
        values = [
            [
                _stored_value(kind, value) for kind, value in zip(
                    kinds,
                    [r.get(n) for n in names] if isinstance(r, dict) else list(r)[: len(names)],
                )
            ]
            for r in rows_data
        ]
        if values:
            insert = exp.Insert(this=table.copy(), expression=exp.Values(expressions=[
                exp.Tuple(expressions=[exp.Placeholder() for _ in names]),
            ]))
            con.executemany(insert.sql(dialect="sqlite"), values)
        # The budgets cover the statement and its fetch, not loading the rows.
        # No string or blob the statement builds may pass the value limit.
        con.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, max_value_bytes)
        con.set_progress_handler(_within_budget, _PROGRESS_INTERVAL)
        sql = tree.sql(dialect="sqlite")
        if scalar_probe and not _sqlite_probe_is_scalar(con, sql):
            return columns_meta, [], _NON_SCALAR_PROBE
        cur = con.execute(sql)
        out_names = [d[0] for d in cur.description]
        out_rows = [list(r) for r in _read_cursor_bounded(cur, budget)]
    except SourceResultTooLargeError as exc:
        return columns_meta, [], f"This query on the $KPIs table returns too much: {exc}"
    except NumericError as exc:
        return columns_meta, [], str(exc)
    except sqlite3.Error as exc:
        if failures:
            return columns_meta, [], failures[0]
        if progress["steps"] > max_steps:
            return columns_meta, [], (
                "This query on the $KPIs table needs more work than one "
                "scorecard statement may use. Read the $KPIs table once, "
                "without joining it to itself."
            )
        if getattr(exc, "sqlite_errorname", "") == "SQLITE_TOOBIG":
            return columns_meta, [], (
                "This query on the $KPIs table builds a value larger than "
                f"{max_value_bytes} bytes (KPI_STATEMENT_MAX_VALUE_BYTES)."
            )
        return columns_meta, [], (
            f"This query on the $KPIs table is not supported: {exc}. "
            "Select columns, filter, group, and aggregate the KPI rows only."
        )
    finally:
        con.close()
        _NUMERIC_FAILURE.reset(failure_token)

    if out_kinds is None or len(out_kinds) != len(out_names):
        return columns_meta, [], (
            "This query on the $KPIs table is not supported: "
            "its result columns could not be typed."
        )
    for row in out_rows:
        for pos, kind in enumerate(out_kinds):
            if kind == "boolean" and row[pos] is not None:
                row[pos] = bool(row[pos])
            elif kind == "numeric" and row[pos] is not None:
                try:
                    row[pos] = _to_decimal(row[pos])
                except InvalidOperation:
                    pass

    typed_input = any(isinstance(column, dict) for column in columns_meta)
    out_cols = []
    for name, kind in zip(out_names, out_kinds):
        incoming = meta_by_name.get(name.lower())
        if (isinstance(incoming, dict) and name.lower() not in computed
                and _canonical_kpi_col_kind(incoming, name) == kind):
            out_cols.append(incoming)
        elif typed_input and kind is not None:
            out_cols.append({"name": name, "type": kind})
        else:
            out_cols.append(name)
    return out_cols, out_rows, None
