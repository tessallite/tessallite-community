"""PostgreSQL time-of-query functions, rendered for each source (Bug-11051).

Sibling of ``shared/sqlglot_compat.py`` (which registers it). A query may name
the time it runs with PostgreSQL's functions that take no argument:
``CURRENT_DATE``, ``CURRENT_TIME``, ``CURRENT_TIMESTAMP``, ``LOCALTIME``,
``LOCALTIMESTAMP``, ``now()`` and ``transaction_timestamp()``. sqlglot 30.x
renders some of them in a form the target refuses, or as a value of another
type. This module registers the corrections on sqlglot's own dialect classes,
so every rendering through sqlglot gets them and no caller branches on the
connector.

What is corrected (the rest sqlglot already renders correctly):

* PostgreSQL: ``CURRENT_TIME`` is a keyword; sqlglot writes
  ``CURRENT_TIME()``, a syntax error.
* Redshift: the time keywords are deprecated leader-only functions. Cast
  ``GETDATE()`` to the requested type, preserving the KPI compiler's form.
* BigQuery has no ``LOCALTIME`` or ``LOCALTIMESTAMP``: its time of day is
  ``CURRENT_TIME()`` and its date and time without a zone is
  ``CURRENT_DATETIME()``.
* SQL Server has none of the keywords. ``GETDATE()`` is its date and time
  without a zone; the date and the time of day are casts of it. sqlglot writes
  ``GETDATE()`` for ``CURRENT_DATE``, which carries the time of day and so
  compares differently from a date.
* Spark accepts its local timestamp as ``LOCALTIMESTAMP()``, with parentheses.
* ``transaction_timestamp()`` is PostgreSQL's other spelling of
  ``CURRENT_TIMESTAMP``; sqlglot reads ``now()`` that way but not this one, so
  it reached every source by its PostgreSQL name.

Only the forms without an argument are corrected. A precision or time-zone
argument is left to sqlglot's own rendering.

Not corrected, because the source has no such value: a time of day on Spark.
The source refuses the query.
"""
from __future__ import annotations

import re
from collections.abc import Iterator
from enum import Enum, auto

from sqlglot import exp
from sqlglot.dialects.bigquery import BigQuery
from sqlglot.dialects.postgres import Postgres
from sqlglot.dialects.redshift import Redshift
from sqlglot.dialects.spark import Spark
from sqlglot.dialects.tsql import TSQL
from sqlglot.errors import SqlglotError


# PostgreSQL clock functions SQLGlot leaves as anonymous calls, also used by
# the standard SQL function policy.
TIME_OF_QUERY_FUNCTIONS = frozenset({
    "clock_timestamp", "statement_timestamp", "timeofday",
    "now", "transaction_timestamp",
})
_RELATIVE_DATE_INPUTS = frozenset({"now", "today", "tomorrow", "yesterday"})
_DATE_INPUT_WORD = re.compile(r"[a-z]+")
_TEMPORAL_CONSTRUCTORS = (exp.Date, exp.Time, exp.Timestamp)
_PG_TEMPORAL_TYPES = {
    name.lower(): exp.DType[name] for name in ("DATE", "TIME", "TIMETZ", "TIMESTAMP", "TIMESTAMPTZ")
}
_TIME_TYPES = frozenset({exp.DType.TIME, exp.DType.TIMETZ})
_COMPARISONS = (
    exp.EQ, exp.NEQ, exp.LT, exp.LTE, exp.GT, exp.GTE, exp.NullSafeEQ, exp.NullSafeNEQ,
    exp.Nullif, exp.ArrayContainsAll, exp.ArrayOverlaps,
)
_COMMON_TYPE_FUNCTIONS = (exp.Coalesce, exp.Greatest, exp.Least)
_COMMON_TYPE_WINDOWS = (exp.Lag, exp.Lead)
_COMMON_TYPE_ARRAY_FUNCTIONS = (
    exp.ArrayConcat, exp.ArrayAppend, exp.ArrayPrepend, exp.ArrayPosition, exp.ArrayRemove,
)
_COERCION_NODES = (
    *_COMPARISONS, *_COMMON_TYPE_FUNCTIONS, *_COMMON_TYPE_ARRAY_FUNCTIONS, *_COMMON_TYPE_WINDOWS,
    exp.WidthBucket, exp.Overlaps,
    exp.Between, exp.In, exp.Case, exp.Array, exp.Values, exp.Join, exp.DPipe,
)
# A fixed ISO date supplies the day for zone rules. A numeric offset needs no
# zone rule at all. Other text forms may use the source's current date.
_FIXED_TIMETZ_INPUT = re.compile(
    r"(?:[0-9]{4,}-[0-9]{2}-[0-9]{2}[ T][0-9]{1,2}:[0-9]{2}.*"
    r"|(?:t\s*)?[0-9]{1,2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]+)?)?\s*[+-][0-9:]+(?:\s*,)?)",
    re.IGNORECASE,
)
_TIME_INPUT = re.compile(
    r"(?:t\s*)?(?:[0-9]{1,2}:[0-9]{1,2}(?::[0-9]{1,2})?|(?:[01][0-9]|2[0-4])[0-5][0-9](?:[0-6][0-9])?)"
    r"(?:\.[0-9]+)?(?:$|[\s,a-z])",
    re.IGNORECASE,
)


def _temporal_cast_type(node: exp.Expression | None) -> exp.DType | None:
    if isinstance(node, _TEMPORAL_CONSTRUCTORS):
        return _PG_TEMPORAL_TYPES[node.key]
    if not isinstance(node, exp.Cast):
        return None
    # ARRAY input can invoke a temporal element's input conversion too.
    for target in node.to.find_all(exp.DataType):
        if target.this in exp.DataType.TEMPORAL_TYPES:
            return target.this
        kind = target.args.get("kind")
        if (isinstance(kind, exp.Dot) and isinstance(kind.this, exp.Identifier)
                and isinstance(kind.expression, exp.Identifier)):
            schema, name = (p.name if p.quoted else p.name.lower() for p in (kind.this, kind.expression))
            if schema == "pg_catalog":
                return _PG_TEMPORAL_TYPES.get(name)
    return None


def _has_relative_date_words(value: str) -> bool:
    return not _RELATIVE_DATE_INPUTS.isdisjoint(_DATE_INPUT_WORD.findall(value.casefold()))


def has_fixed_temporal_literal_input(pg_type: str, value: str) -> bool:
    """Recognise literals for which PostgreSQL's stable input needs no clock."""
    value = value.strip()
    if pg_type == "date":
        return bool(re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value))
    if pg_type == "time":
        return bool(_TIME_INPUT.fullmatch(value))
    if pg_type == "timetz":
        return bool(_FIXED_TIMETZ_INPUT.fullmatch(value)) and not _has_relative_date_words(value)
    return False


def _uses_current_zone_offset(operand: exp.Expression, zone: exp.Expression) -> bool:
    # PostgreSQL can implicitly convert TIME to TIMETZ using the session
    # offset. Before binding, an unresolved operand may be either type.
    operand = operand.unnest()
    source = _temporal_cast_type(operand)
    if source is None and isinstance(operand.type, exp.DataType):
        source = operand.type.this
    if source in (None, exp.DType.UNKNOWN, exp.DType.TIME):
        return True
    # TIMETZ has no date for resolving a named zone. An interval supplies
    # the offset directly, and a timestamp supplies its own date.
    return source == exp.DType.TIMETZ and not isinstance(zone.unnest(), exp.Interval)


def common_type_operands(node: exp.Expression) -> tuple[exp.Expression | None, ...]:
    if isinstance(node, exp.Case):
        return (*(branch.args["true"] for branch in node.args["ifs"]), node.args.get("default"))
    if isinstance(node, exp.Nullif):
        return node.this, node.expression
    if isinstance(node, _COMMON_TYPE_WINDOWS):
        # The row offset is an integer. Only the value and default share a type.
        return node.this, node.args.get("default")
    return node.this, *node.expressions


def values_columns(node: exp.Values) -> Iterator[tuple[exp.Expression, ...]]:
    return zip(*(row.expressions for row in node.expressions))


def _coercion_operand_type(operand: exp.Expression) -> exp.DType | None:
    if isinstance(operand, exp.Interval):
        return exp.DType.INTERVAL
    temporal = _temporal_cast_type(operand)
    if temporal is not None:
        return temporal
    if isinstance(operand, exp.Array):
        types = set(_coercion_operand_types(*operand.expressions))
        if len(types) == 1:
            return types.pop()
        if not types and operand.expressions:
            # An array of only bare literals cannot supply TIME or TIMETZ.
            return exp.DType.ARRAY
    if isinstance(operand, (*_COMMON_TYPE_FUNCTIONS, exp.Case, exp.Nullif)):
        types = set(_coercion_operand_types(*common_type_operands(operand)))
        if len(types) == 1:
            return types.pop()
        if None in types:
            # A generic inferred result can hide an unresolved PostgreSQL
            # common-type input, for example a column paired with bare text.
            return None
    kind = operand.to if isinstance(operand, exp.Cast) else operand.type
    while isinstance(kind, exp.DataType) and kind.this == exp.DType.ARRAY:
        kind = next(iter(kind.expressions), None)
    if isinstance(kind, exp.DataType) and kind.this not in (exp.DType.UNKNOWN, exp.DType.USERDEFINED):
        return kind.this
    return None


def _coercion_operand_types(
    *operands: exp.Expression | None,
) -> Iterator[exp.DType | None]:
    # Literal input conversion is checked separately, including untyped text.
    for operand in operands:
        if operand is None:
            continue
        operand = operand.unnest()
        if not isinstance(operand, (exp.Literal, exp.ByteString, exp.Null, exp.Boolean)):
            yield _coercion_operand_type(operand)


def _operands_may_coerce_time(
    *operands: exp.Expression | None, check_unresolved_text: bool,
) -> bool:
    # Two unresolved operands can also be TIME and TIMETZ. Keep their
    # multiplicity so they cannot be mistaken for a single operand.
    types = list(_coercion_operand_types(*operands))
    unresolved = types.count(None)
    return (
        unresolved > 1
        or _TIME_TYPES.issubset(types)
        or (unresolved > 0 and not _TIME_TYPES.isdisjoint(types))
        or (
            (exp.DType.TIMETZ in types or (check_unresolved_text and unresolved > 0))
            and any(
                _common_type_input(operand) is _UntypedInput.MAY_REQUIRE_OFFSET
                for operand in operands if operand is not None
            )
        )
    )


def _may_coerce_time(
    node: exp.Expression, *, check_unresolved_text: bool = False,
) -> bool:
    def may_coerce(*operands: exp.Expression | None) -> bool:
        return _operands_may_coerce_time(*operands, check_unresolved_text=check_unresolved_text)

    if isinstance(node, _COMPARISONS):
        return may_coerce(node.this, node.expression)
    if isinstance(node, exp.WidthBucket):
        # Only the two-argument form compares a value with typed thresholds.
        return node.args.get("threshold") is not None and may_coerce(node.this, node.args["threshold"])
    if isinstance(node, exp.Join):
        # These joins compare pairs of columns whose types are unresolved here.
        return bool(node.args.get("using")) or node.args.get("method") == "NATURAL"
    if isinstance(node, (exp.DPipe, *_COMMON_TYPE_ARRAY_FUNCTIONS)):
        return may_coerce(node.this, node.expression, *node.expressions)
    if isinstance(node, exp.Between):
        return any(may_coerce(node.this, node.args[bound]) for bound in ("low", "high"))
    if isinstance(node, exp.Overlaps):
        left, right = node.this.unnest(), node.expression.unnest()
        return not (isinstance(left, exp.Tuple) and isinstance(right, exp.Tuple)) or may_coerce(
            *left.expressions, *right.expressions,
        )
    if isinstance(node, exp.In):
        return may_coerce(node.this, *node.expressions, node.args.get("query"))
    if isinstance(node, exp.Case):
        return may_coerce(*common_type_operands(node)) or any(
            may_coerce(node.this, branch.this) for branch in node.args["ifs"]
        )
    if isinstance(node, exp.Array):
        return may_coerce(*node.expressions)
    if isinstance(node, exp.Values):
        # Each column resolves a common type across its rows.
        return any(may_coerce(*column) for column in values_columns(node))
    return may_coerce(*common_type_operands(node))


class _UntypedInput(Enum):
    FIXED = auto()
    MAY_REQUIRE_OFFSET = auto()


def _common_type_input(projection: exp.Expression) -> exp.DType | _UntypedInput | None:
    operand = projection.unalias().unnest()
    if isinstance(operand, exp.Null):
        return _UntypedInput.FIXED
    if isinstance(operand, exp.Literal) and not operand.is_string:
        return exp.DType.DECIMAL
    if isinstance(operand, exp.Literal) or (
        isinstance(operand, exp.ByteString) and not operand.args.get("is_bytes")
    ):
        value = operand.this.strip()
        # A single alphabetic word cannot supply an offset-dependent time
        # except for relative keywords. Other forms can include delimiters,
        # escape sequences, or arrays, so keep them as candidates.
        if not value or _FIXED_TIMETZ_INPUT.fullmatch(value) or (
            value.isascii() and value.isalpha() and value.casefold() not in _RELATIVE_DATE_INPUTS
        ):
            return _UntypedInput.FIXED
        return _UntypedInput.MAY_REQUIRE_OFFSET
    if isinstance(operand, exp.Boolean):
        return exp.DType.BOOLEAN
    kind = _coercion_operand_type(operand)
    # A bare ARRAY type does not identify its element's coercion.
    return None if kind == exp.DType.ARRAY else kind


def _unresolved_operands_may_coerce_clock(
    tree: exp.Expression, schema: dict[str, dict[str, str]] | None,
) -> bool:
    if not any(_may_coerce_time(node, check_unresolved_text=True) for node in tree.find_all(*_COERCION_NODES)):
        return False

    from shared.sqlglot_postgres_functions import annotate_source_types

    # When a candidate's type remains unknown, bare text could still be
    # coerced to TIMETZ, including in comparisons against a direct column.
    typed = tree.copy()
    try:
        annotate_source_types(typed, schema or {})
    except SqlglotError:
        return True
    if any(_may_coerce_time(node, check_unresolved_text=True) for node in typed.find_all(*_COERCION_NODES)):
        return True
    if tree.find(exp.Subquery, exp.CTE, exp.Values) is None:
        return False
    # SQLGlot takes a VALUES alias's type from its first row. PostgreSQL
    # resolves the whole column, so later time values can change that type.
    for values in typed.find_all(exp.Values):
        for first, *later in values_columns(values):
            if _common_type_input(first) not in _TIME_TYPES and any(
                (kind := _common_type_input(item)) is None or kind in _TIME_TYPES for item in later
            ):
                return True
    return _set_operations_may_coerce_clock(typed, check_derived_output=True)


def _set_output_type(
    left: exp.DType | _UntypedInput | None,
    right: exp.DType | _UntypedInput | None,
) -> exp.DType | None:
    if left is None or right is None:
        return None
    if isinstance(left, _UntypedInput):
        left, right = right, left
    if isinstance(left, _UntypedInput):
        return exp.DType.TEXT
    if isinstance(right, _UntypedInput):
        if right is _UntypedInput.MAY_REQUIRE_OFFSET and left == exp.DType.TIMETZ:
            return None
        return left
    if left == right:
        return left
    if left in exp.DataType.TEMPORAL_TYPES or right in exp.DataType.TEMPORAL_TYPES:
        return None
    # Either candidate is non-temporal. Only that property is needed by the
    # outer operation, so the exact PostgreSQL promotion is immaterial here.
    return left


def _set_operations_may_coerce_clock(
    tree: exp.Expression, *, check_derived_output: bool = False,
) -> bool:
    output_types: dict[int, tuple[exp.DType, ...]] = {}

    def operand_types(query: exp.Expression) -> tuple[exp.DType | _UntypedInput | None, ...] | None:
        query = query.unnest()
        if isinstance(query, exp.Select) and not query.is_star:
            return tuple(_common_type_input(item) for item in query.expressions)
        return output_types.get(id(query))

    # PostgreSQL resolves each pair independently. A parent combines the
    # resolved outputs of its children, including parenthesized operations.
    for node in reversed(list(tree.find_all(exp.SetOperation, bfs=False))):
        left = operand_types(node.left)
        right = operand_types(node.right)
        if not left or not right or len(left) != len(right) or node.args.get("by_name"):
            return True
        resolved = []
        for left_type, right_type in zip(left, right):
            kind = _set_output_type(left_type, right_type)
            if kind is None:
                return True
            # Inferred set outputs can retain the literal's text type even
            # when PostgreSQL adopts the other projection's time type.
            if check_derived_output and kind in _TIME_TYPES and (
                isinstance(left_type, _UntypedInput) or isinstance(right_type, _UntypedInput)
            ):
                return True
            resolved.append(kind)
        output_types[id(node)] = tuple(resolved)
    return False


def _func_has_offset_sensitive_literal(tree: exp.Expression) -> bool:
    """Whether a routine call receives an untyped literal that may acquire TIMETZ."""
    from shared.semantic.standard_sql_functions import _FUNCTION_SYNTAX

    for node in tree.find_all(exp.Func):
        if type(node) in _FUNCTION_SYNTAX:
            continue
        if type(node) is exp.If and isinstance(node.parent, exp.Case) and node.arg_key == "ifs":
            continue
        for arg in node.iter_expressions():
            if _common_type_input(arg) is _UntypedInput.MAY_REQUIRE_OFFSET:
                return True
    return False


def has_time_of_query(
    tree: exp.Expression, *, sql: str, dialect: str = "postgres",
    schema: dict[str, dict[str, str]] | None = None,
    check_routines: bool = True,
) -> bool:
    """Whether an answer may depend on the source clock or an unknown function."""
    from shared.semantic.standard_sql_functions import has_unresolved_source_function

    if tree.find(
        exp.CurrentDate, exp.CurrentDatetime, exp.CurrentTime, exp.CurrentTimestamp,
        exp.Localtime, exp.Localtimestamp,
    ) is not None:
        return True
    # A permitted source function can consult the clock independently of its
    # arguments. A parser allow-list entry does not identify its definition.
    if check_routines and has_unresolved_source_function(tree, sql=sql, dialect=dialect):
        return True
    if _func_has_offset_sensitive_literal(tree):
        return True
    for node in tree.find_all(exp.AtTimeZone):
        if _uses_current_zone_offset(node.this, node.args["zone"]):
            return True

    from shared.sqlglot_compat import postgres_text_literal

    for cast in tree.find_all(exp.Cast, *_TEMPORAL_CONSTRUCTORS):
        target = _temporal_cast_type(cast)
        if target is None:
            continue
        operand = cast.this.unnest() if cast.this is not None else None
        value = postgres_text_literal(operand)
        if isinstance(value, exp.Null):
            continue
        if isinstance(value, exp.Literal):
            # PostgreSQL can recognise relative words alongside other fields.
            if value.is_string and (
                _has_relative_date_words(value.this)
                or (target == exp.DType.TIMETZ and not _FIXED_TIMETZ_INPUT.fullmatch(value.this.strip()))
            ):
                return True
            continue
        source = _temporal_cast_type(value)
        if target == exp.DType.TIMETZ and source == exp.DType.TIME:
            # PostgreSQL attaches the session zone's offset on the source's
            # current date, even when the time is a fixed typed literal.
            return True
        if source is None:
            # A column or computed expression can produce relative text. An
            # inner temporal cast is already typed and is checked on its own.
            return True

    if any(_may_coerce_time(node) for node in tree.find_all(*_COERCION_NODES)):
        return True
    if _unresolved_operands_may_coerce_clock(tree, schema):
        return True

    for node in tree.find_all(exp.Literal, exp.ByteString):
        value = postgres_text_literal(node)
        if not isinstance(value, exp.Literal) or not value.is_string:
            continue
        # SQLGlot can leave PostgreSQL E-string escapes undecoded.
        may_be_relative = _has_relative_date_words(value.this) or (
            isinstance(node, exp.ByteString) and "\\" in value.this
        )
        raw = value.this.strip()
        if not may_be_relative and (not _TIME_INPUT.match(raw) or _FIXED_TIMETZ_INPUT.fullmatch(raw)):
            continue
        # A bare outer SELECT item is returned as text. Elsewhere the source
        # can coerce an untyped literal to a temporal type, even without a CAST.
        item = node
        while isinstance(item.parent, (exp.Alias, exp.Paren)):
            item = item.parent
        if item.parent is tree and isinstance(tree, exp.Select) and item.arg_key == "expressions":
            continue
        # An explicit cast or constructor supplies the literal's input type.
        # Other time-shaped literals may acquire TIMETZ from their context.
        if may_be_relative or not isinstance(item.parent, (exp.Cast, exp.Interval, *_TEMPORAL_CONSTRUCTORS)):
            return True
    return _set_operations_may_coerce_clock(tree)


def _bare(keyword_sql):
    """A transform for the form without an argument; any other form falls back
    to sqlglot's function rendering."""

    def render(self, expression: exp.Expression) -> str:
        if expression.args.get("this") is not None:
            return self.function_fallback_sql(expression)
        return keyword_sql(self)

    return render


def _keyword(text: str):
    return _bare(lambda self: text)


def _cast_of_now(type_name: str):
    """The source's own date and time, cast to *type_name*."""
    return _bare(lambda self: self.sql(exp.cast(exp.CurrentTimestamp(), type_name)))


_TRANSFORMS = {
    Postgres: {exp.CurrentTime: _keyword("CURRENT_TIME")},
    Spark: {exp.Localtimestamp: _bare(lambda self: self.func("LOCALTIMESTAMP"))},
    # These keywords are deprecated leader-only functions on Redshift.
    # Preserve the KPI compiler's working casts through this shared owner.
    Redshift: {
        # Bug-12981: Redshift cannot cast TIMESTAMP directly to TIMETZ.
        # TIME -> TIMETZ attaches the connection's current session zone.
        exp.CurrentTime: _bare(lambda self: self.sql(
            exp.cast(exp.cast(exp.CurrentTimestamp(), "TIME"), "TIMETZ"),
        )),
        exp.Localtime: _cast_of_now("TIME"),
        exp.Localtimestamp: _cast_of_now("TIMESTAMP"),
    },
    BigQuery: {
        exp.Localtime: _keyword("CURRENT_TIME()"),
        exp.Localtimestamp: _keyword("CURRENT_DATETIME()"),
    },
    TSQL: {
        exp.CurrentDate: _cast_of_now("DATE"),
        exp.CurrentTime: _cast_of_now("TIME"),
        exp.Localtime: _cast_of_now("TIME"),
        exp.Localtimestamp: _bare(lambda self: self.sql(exp.CurrentTimestamp())),
    },
}


def register_time_of_query_patches() -> None:
    """Register the corrections. Safe to call multiple times."""
    for dialect, transforms in _TRANSFORMS.items():
        dialect.Generator.TRANSFORMS.update(transforms)
    Postgres.Parser.FUNCTIONS.setdefault(
        "TRANSACTION_TIMESTAMP", exp.CurrentTimestamp.from_arg_list,
    )
