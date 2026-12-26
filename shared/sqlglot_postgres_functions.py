"""Preserve PostgreSQL function semantics when a statement changes dialect."""
from __future__ import annotations

import math
import re
from decimal import ROUND_HALF_UP, Context, Decimal, InvalidOperation, localcontext
from functools import reduce
from sys import float_info

from sqlglot import exp

from shared.aggregate_type_mapping import numeric_column_shape
from shared.semantic.mathematical_functions import (
    FUNCTIONS_BY_NAME, has_postgres_math_translation, has_volatile_mathematics, mathematical_function_name,
)
from shared.sqlglot_compat import exact_decimal_literal

_LOG_DIALECTS = {"bigquery", "redshift", "snowflake", "spark", "tsql"}
# The owner accepts a source LOG that differs from PostgreSQL's by less than this (decision #66).
_LOG_ABSOLUTE_ERROR = 0.0001
_LN10 = math.log(10)
_BIGQUERY_COMPARISONS = (exp.EQ, exp.NEQ, exp.LT, exp.LTE, exp.GT, exp.GTE, exp.NullSafeEQ, exp.NullSafeNEQ)
_POSTGRES_INTEGER_BITS = {exp.DataType.Type.SMALLINT: 16, exp.DataType.Type.INT: 32, exp.DataType.Type.BIGINT: 64}
_TSQL_LIKE_COLLATION = "Latin1_General_100_BIN2"
_TSQL_CHARACTER_COUNT_COLLATION = "Latin1_General_100_CS_AS_SC"
_TSQL_LIKE_LITERALS = {"[": "[[]", "%": "[%]", "_": "[_]"}
# PostgreSQL text types SQLGlot writes as SQL Server code-page types.
_TSQL_CODE_PAGE_TEXT = {exp.DataType.Type.TEXT, exp.DataType.Type.VARCHAR,
                        exp.DataType.Type.CHAR, exp.DataType.Type.BPCHAR}


class PostgresFunctionUnavailable(ValueError):
    """The target cannot evaluate this form with PostgreSQL semantics."""


def _omit_positions_beside_a_star(tree: exp.Expression) -> None:
    """Take ``ORDER BY 1`` and its like out of a tree that is only typed.

    A position names an output column. Beside an unexpanded ``*`` the select
    list does not show which one, and SQLGlot asserts or reads a wrong column.
    A position carries no type, so inference loses nothing (Bug-19628).
    """
    for query in tree.find_all(exp.Query):
        if not query.is_star:
            continue
        order, group, distinct = (query.args.get(key) for key in ("order", "group", "distinct"))
        keys = [(item, item.this) for item in order.expressions] if order else []
        keys += [(item, item) for item in group.expressions] if group else []
        on = distinct.args.get("on") if isinstance(distinct, exp.Distinct) else None
        keys += [(item, item) for item in on.expressions] if on else []
        for item, key in keys:
            if key.is_int:
                item.pop()


def annotate_source_types(
    tree: exp.Expression, schema, *, mark_physical_columns: bool = False, exposed_columns: dict | None = None,
) -> None:
    """Use SQLGlot qualification for inference without changing result names.

    With ``exposed_columns``, ``*`` is expanded on the qualified copy only, so
    names read through a star are typed, and the dict maps each query of the
    original tree to its output names (``None`` while a star stays unknown).
    """
    from sqlglot.optimizer.annotate_types import annotate_types
    from sqlglot.optimizer.qualify import qualify
    from sqlglot.schema import ensure_schema

    schema = ensure_schema(schema, dialect="postgres")
    original = list(tree.walk())
    typed = tree.copy()
    for index, node in enumerate(typed.walk()):
        node.meta["source_type_index"] = index
    if exposed_columns is not None:
        from sqlglot.optimizer.scope import traverse_scope

        # A positional alias list can make an unknown star appear fully
        # expanded during qualification. Preserve uncertainty through nested stars.
        unknown_stars = set()
        # Physical types belong to the original names. Present positional
        # aliases as a derived projection so qualification can trace each
        # renamed column to its declaration, including through another star.
        for scope in traverse_scope(typed):
            stars = [item for item in scope.expression.expressions if item.is_star]
            for name, (_, source) in scope.selected_sources.items():
                physical = isinstance(source, exp.Table)
                names = schema.column_names(source) if physical else None
                unknown = not names if physical else id(source.expression) in unknown_stars
                if unknown and any(not isinstance(star, exp.Column) or star.table == name for star in stars):
                    unknown_stars.add(id(scope.expression))
                if names and source.alias_column_names:
                    relation = source.copy()
                    alias = relation.args.pop("alias")
                    fields = [exp.column(name, quoted=True) for name in names]
                    projection = exp.select(*fields).from_(relation)
                    source.replace(exp.Subquery(this=projection, alias=alias))
    _omit_positions_beside_a_star(typed)
    typed = qualify(
        typed, schema=schema, dialect="postgres", infer_schema=False,
        expand_alias_refs=False, expand_stars=exposed_columns is not None,
        allow_partial_qualification=True, validate_qualify_columns=False,
    )
    for node in typed.walk():
        index = node.meta.get("source_type_index")
        if exposed_columns is not None and index is not None and isinstance(node, exp.Query):
            known = id(node) not in unknown_stars and not any(item.unalias().is_star for item in node.selects)
            exposed_columns[id(original[index])] = node.named_selects if known else None
        if exposed_columns is not None and index is not None and isinstance(node, exp.Column):
            original[index].meta["qualified_input"] = (node.table, node.name)
        if node.type is not None and any(dtype.is_type("unknown") for dtype in node.type.find_all(exp.DataType)):
            node.type = None
    annotate_types(typed, schema=schema, dialect="postgres", overwrite_types=False)
    if mark_physical_columns:
        from sqlglot.optimizer.scope import traverse_scope

        for scope in traverse_scope(typed):
            for column in scope.columns:
                index = column.meta.get("source_type_index")
                source = scope.sources.get(column.table)
                if index is not None and isinstance(source, exp.Table):
                    # SQLGlot can skip a column beneath a cast whose output
                    # type is already known. Recover its declared input type
                    # from the qualified physical table.
                    if column.type is None or column.type.is_type("unknown"):
                        column.type = schema.get_column_type(source, column)
                    original[index].meta["declared_source_column"] = True
    for node in typed.walk():
        index = node.meta.get("source_type_index")
        if index is not None and node.type is not None:
            original[index].type = node.type.copy()


def _refuse(dialect: str, expression: str) -> None:
    raise PostgresFunctionUnavailable(f"The {dialect} source cannot preserve PostgreSQL {expression}.")


def has_repeatable_arguments(node: exp.Expression) -> bool:
    return not has_volatile_mathematics(node) and node.find(exp.Anonymous, exp.Uuid, exp.Subquery) is None


# The text type each source writes a CONCAT argument as (Redshift's bare VARCHAR is 256 long).
_CONCAT_TEXT = {"bigquery": "STRING", "databricks": "STRING", "redshift": "VARCHAR(65535)",
                "snowflake": "VARCHAR", "spark": "STRING"}


def _concat(node: exp.Concat, dialect: str) -> exp.Expression:
    """PostgreSQL CONCAT skips NULL arguments and writes every other one as text.

    Each argument becomes COALESCE(CAST(arg AS text), ''). A value's text form follows the
    source (1.50 can read 1.5, true can read true rather than t); the owner accepts that
    representation difference (6 Dec 2026). SQL Server's CONCAT already skips NULLs, but
    cuts its result to 8,000 bytes unless an argument is a MAX type.
    """
    if dialect == "tsql":
        parts = [_tsql_unicode_text(arg) for arg in node.expressions]
        if not parts:
            _refuse(dialect, "CONCAT without arguments")
        if len(parts) == 1:   # SQL Server's CONCAT takes at least two arguments
            return exp.Coalesce(this=parts[0], expressions=[exp.National(this="")])
        result = node.copy()
        result.set("expressions", parts)
        return result
    parts = []
    for arg in node.expressions:
        value = arg.unnest()
        if isinstance(value, exp.Null) or (isinstance(value, exp.Literal) and value.is_string):
            parts.append(exp.Literal.string("") if isinstance(value, exp.Null) else value.copy())
            continue
        text = arg.copy() if arg.type is not None and arg.type.is_type("text", "varchar") else exp.cast(
            arg.copy(), exp.DataType.build(_CONCAT_TEXT[dialect], dialect=dialect))
        parts.append(exp.Coalesce(this=text, expressions=[exp.Literal.string("")]))
    if not parts:
        _refuse(dialect, "CONCAT without arguments")
    if dialect == "redshift":   # Redshift's CONCAT takes two arguments
        return reduce(lambda left, right: exp.DPipe(this=left, expression=right), parts)
    return exp.Concat(expressions=parts)


def _bigquery_uncollated_text(value: exp.Expression) -> exp.Expression:
    if isinstance(value, exp.Null):
        return value.copy()
    return exp.Anonymous(this="COLLATE", expressions=[value.copy(), exp.Literal.string("")])


def is_code_point_collation(node: exp.Collate) -> bool:
    """``COLLATE pg_catalog.ucs_basic``: UTF-8 only, so text orders by code point (UTF-8 bytes)."""
    collation = node.expression
    if isinstance(collation, exp.Dot):
        parts = [collation.this, collation.expression]
    else:
        parts = collation.parts if isinstance(collation, exp.Column) else []
    name_parts = [part.name if part.quoted else part.name.lower() for part in parts
                  if isinstance(part, exp.Identifier)]
    return len(parts) == 2 and name_parts == ["pg_catalog", "ucs_basic"]


def _bigquery_binary_extremum_args(args: list[exp.Expression], name: str) -> list[exp.Expression]:
    values = []
    explicit_binary = False
    for arg in args:
        value = arg.unnest()
        if isinstance(value, exp.Collate):
            if not is_code_point_collation(value):
                _refuse("bigquery", f"{name} with a PostgreSQL collation other than pg_catalog.ucs_basic")
            explicit_binary = True
            value = value.this.unnest()
        if value.find(exp.Collate) is not None or not (
            isinstance(value, exp.Null) or (value.type is not None and value.type.is_type("text", "varchar"))
        ):
            _refuse("bigquery", f"{name} without proven text arguments for pg_catalog.ucs_basic")
        values.append(value)
    if not explicit_binary:
        _refuse("bigquery", f"{name} with unproven PostgreSQL text collation")
    # A direct explicit collation takes precedence over implicit collations
    # on any operand. Strip collation from every BigQuery input so a native
    # column's collation cannot propagate through COALESCE into the extremum.
    return [_bigquery_uncollated_text(value) for value in values]


def _bigquery_extremum_result_has_local_collation(node: exp.Expression) -> bool:
    # BigQuery has no explicit binary collation that can propagate to another
    # expression. A direct comparison is lowered separately once both operands
    # have been visited. A final output column can carry uncollated text.
    while isinstance(node.parent, exp.Paren):
        node = node.parent
    if isinstance(node.parent, _BIGQUERY_COMPARISONS):
        return True
    if isinstance(node.parent, exp.Alias):
        node = node.parent
    select = node.parent
    return (
        isinstance(select, exp.Select) and node.arg_key == "expressions"
        and (select.parent is None or isinstance(select.parent, exp.Create) and select.arg_key == "expression")
    )


def _bigquery_extremum_comparison(node: exp.Binary) -> None:
    args = (node.this.unnest(), node.expression.unnest())
    if not any(arg.meta.get("bigquery_binary_extremum") for arg in args):
        return
    for key, arg in zip(("this", "expression"), args):
        if arg.meta.get("bigquery_binary_extremum") or isinstance(arg, exp.Null):
            continue
        if arg.find(exp.Collate) is not None or not (
            arg.type is not None and arg.type.is_type("text", "varchar")
        ):
            _refuse("bigquery", "text extrema comparison without proven pg_catalog.ucs_basic collation")
        # An explicitly collated peer would otherwise supply its collation to
        # the uncollated extremum. PostgreSQL gives the explicit ucs_basic
        # choice priority over a peer column's implicit collation.
        node.set(key, _bigquery_uncollated_text(arg))


def _temporal_extremum_args(
    args: list[exp.Expression], name: str, dialect: str,
) -> tuple[list[exp.Expression], exp.DataType]:
    """Resolve PostgreSQL's common temporal type: DATE promotes to the timestamp type."""
    kinds = []
    zone_free = zoned = None
    for arg in args:
        value = arg.unnest()
        if isinstance(value, exp.Null) or (isinstance(value, exp.Literal) and value.is_string):
            # PostgreSQL gives an untyped argument the common type of the others.
            kinds.append(None)
            continue
        kind = value.type
        if kind is None:
            _refuse(dialect, f"{name} without a proven common temporal type")
        if dialect == "bigquery" and kind.is_type("timestamp") and value.meta.get("declared_source_column"):
            # A BigQuery physical TIMESTAMP represents an instant. The
            # PostgreSQL spelling TIMESTAMP in an explicit cast is zone-free.
            kinds.append("timestamptz")
        elif kind.is_type("datetime", "timestampntz") or (
            kind.is_type("timestamp") and (dialect != "bigquery" or isinstance(value, exp.Cast))
        ):
            kinds.append("datetime")
            if zone_free is None:
                zone_free = kind
        elif kind.is_type("date", "time", "timestamptz") or (dialect == "snowflake" and kind.is_type("timestampltz")):
            kinds.append("timestamptz" if kind.is_type("timestampltz") else kind.this.value.lower())
            if zoned is None and kinds[-1] == "timestamptz":
                zoned = kind
        else:
            _refuse(dialect, f"{name} without a proven common temporal type")
    common = set(kinds) - {None}
    # Snowflake, like PostgreSQL, reads a date or zone-free timestamp as a time in the
    # session time zone, which the connection sets on both (constitution 4.18).
    zoned_mix = (dialect == "snowflake" and len(common) > 1 and "timestamptz" in common
                 and common <= {"date", "datetime", "timestamptz"})
    if len(common) != 1 and common != {"date", "datetime"} and not zoned_mix:
        _refuse(dialect, f"{name} without a proven common temporal type")
    if zoned_mix:
        target, promote = zoned, common - {"timestamptz"}
    else:
        if "datetime" in common:
            target = exp.DataType.build("DATETIME") if dialect == "bigquery" else zone_free
        else:
            target = exp.DataType.build(next(iter(common)))
        # A date promotes to civil midnight of the zone-free timestamp.
        promote = {"date"} if len(common) > 1 else set()
    if dialect == "snowflake":
        # Snowflake types a non-numeric extremum by its first argument, which
        # can be an untyped NULL or text literal.
        promote.add(None)
    args = [exp.cast(arg.copy(), target.copy()) if kind in promote else arg
            for arg, kind in zip(args, kinds, strict=True)]
    return args, target.copy()


_NUMERIC_RANK = {"integer": 0, "decimal": 1, "float": 2}
# PostgreSQL's numeric input accepts ASCII digits and surrounding ASCII white space only.
_INTEGER_TEXT = re.compile(r"[ \t\n\r\f\v]*[+-]?[0-9]+[ \t\n\r\f\v]*")
_NUMBER_TEXT = re.compile(r"[ \t\n\r\f\v]*[+-]?(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?[ \t\n\r\f\v]*")


def _decimal_literal_type(value: Decimal) -> exp.DataType | None:
    """The exact DECIMAL(p, s) of a decimal value, or None beyond the 38 digits a source holds."""
    _, digits, exponent = value.as_tuple()
    scale = max(0, -exponent)
    precision = max(1, max(0, len(digits) + exponent) + scale)
    return None if precision > 38 else exp.DataType.build(f"DECIMAL({precision}, {scale})")


def _numeric_category(value: exp.Expression) -> tuple[str, exp.DataType] | None:
    """PostgreSQL's numeric category and type of an extremum argument, if it is numeric."""
    literal = value.this if isinstance(value, exp.Neg) else value
    if isinstance(literal, exp.Literal) and literal.is_number:
        # PostgreSQL types a number literal by its spelling: an integer is integer
        # or bigint by its size, any other number literal is numeric.
        number = Decimal(literal.this)
        if literal.is_int and abs(number) < 2**63:
            return "integer", exp.DataType.build("INT" if abs(number) < 2**31 else "BIGINT")
        kind = _decimal_literal_type(number)
        return ("decimal", kind) if kind is not None else None
    kind = value.type
    if kind is None:
        return None
    if kind.this in _POSTGRES_INTEGER_BITS:
        return "integer", kind
    if kind.is_type("decimal", "bigdecimal"):
        return "decimal", kind
    if kind.is_type("float", "double"):
        return "float", kind
    return None


def _numeric_unknown_literal(
    text: str, category: str, target: exp.DataType, name: str, dialect: str,
) -> exp.Expression:
    """Convert an untyped literal to the common numeric type as PostgreSQL's input functions do."""
    if category == "integer":
        if not _INTEGER_TEXT.fullmatch(text):
            _refuse(dialect, f"{name} with '{text}', which is not a valid integer")
        number = int(text)
        bits = _POSTGRES_INTEGER_BITS[target.this]
        if not -(2 ** (bits - 1)) <= number < 2 ** (bits - 1):
            _refuse(dialect, f"{name} with '{text}', which is out of range for its integer type")
        return exp.cast(exp.Literal.number(str(number)), target.copy())
    if not _NUMBER_TEXT.fullmatch(text):
        _refuse(dialect, f"{name} with '{text}', which is not a valid number")
    number = Decimal(text.strip())
    if category == "float":
        if abs(number) > Decimal(float_info.max):
            _refuse(dialect, f"{name} with '{text}', which is out of range for double precision")
        return exp.cast(exp.Literal.string(text.strip()), target.copy())
    kind = _decimal_literal_type(number)
    if kind is None:
        _refuse(dialect, f"{name} with '{text}', which has more digits than the source holds")
    return exp.cast(exp.Literal.number(format(number, "f")), kind)


def _numeric_extremum_args(
    args: list[exp.Expression], name: str, dialect: str,
) -> tuple[list[exp.Expression], exp.DataType] | None:
    """Give untyped arguments the common numeric type of the typed ones, as PostgreSQL does.

    Snowflake converts every argument to the type of a non-numeric first argument, and
    Spark compares a mix of text and numbers as text, so an untyped '10' would compare
    as text. Returns None when an argument is not numeric or every argument is already
    typed: the source's own rules then decide.
    """
    kinds: list[tuple[str, exp.DataType] | None] = []
    for arg in args:
        value = arg.unnest()
        if isinstance(value, exp.Null) or (isinstance(value, exp.Literal) and value.is_string):
            kinds.append(None)
            continue
        kind = _numeric_category(value)
        if kind is None:
            return None
        kinds.append(kind)
    known = [kind for kind in kinds if kind is not None]
    if not known or len(known) == len(kinds):
        return None
    category = max((kind[0] for kind in known), key=_NUMERIC_RANK.__getitem__)
    if category == "integer":
        # The widest integer type of the typed arguments.
        target = max((kind[1] for kind in known if kind[0] == category),
                     key=lambda kind: _POSTGRES_INTEGER_BITS[kind.this])
        result_type = target
    elif category == "float":
        target = result_type = exp.DataType.build("DOUBLE")
    else:
        # The narrowest decimal, so a NULL cannot widen the typed arguments' scale away.
        target, result_type = exp.DataType.build("DECIMAL(1, 0)"), exp.DataType.build("DECIMAL")
    lowered = []
    for arg, kind in zip(args, kinds, strict=True):
        value = arg.unnest()
        if kind is not None:
            lowered.append(arg)
        elif isinstance(value, exp.Null):
            # A NULL is skipped; typing it keeps a NULL first argument from deciding the type.
            lowered.append(exp.cast(value.copy(), target.copy()))
        else:
            lowered.append(_numeric_unknown_literal(value.this, category, target, name, dialect))
    return lowered, result_type.copy()


def _snowflake_extremum(node: exp.Greatest | exp.Least) -> exp.Expression:
    """PostgreSQL extrema skip NULLs and compare at the arguments' common type.

    Snowflake's plain extrema return NULL for any NULL argument, and its NULL-skipping
    ones take a non-numeric result type from the first argument, so a DATE first
    would cut the time from a later timestamp, and an untyped '10' first would
    compare later numbers as text.
    """
    name = "GREATEST_IGNORE_NULLS" if isinstance(node, exp.Greatest) else "LEAST_IGNORE_NULLS"
    args = list(node.iter_expressions())
    common_type = None
    if any(arg.unnest().type is not None and arg.unnest().type.this in exp.DataType.TEMPORAL_TYPES
           for arg in args if not isinstance(arg.unnest(), exp.Null)):
        try:
            args, common_type = _temporal_extremum_args(args, node.sql_name(), "snowflake")
        except PostgresFunctionUnavailable:
            pass   # no common type, such as DATE with TIME: Snowflake's own rules decide or report the error
    elif (numeric := _numeric_extremum_args(args, node.sql_name(), "snowflake")) is not None:
        args, common_type = numeric
    result = exp.Anonymous(this=name, expressions=[arg.copy() for arg in args])
    if common_type is not None:
        result.type = common_type
    return result


def _spark_extremum(node: exp.Greatest | exp.Least) -> exp.Expression:
    """Spark extrema already skip NULLs; only untyped literals need the common numeric type."""
    numeric = _numeric_extremum_args(list(node.iter_expressions()), node.sql_name(), "spark")
    if numeric is None:
        return node
    args, common_type = numeric
    result = type(node)(this=args[0].copy(), expressions=[arg.copy() for arg in args[1:]])
    result.type = common_type
    return result


def _bigquery_natural_logarithm(node: exp.Ln) -> exp.Expression:
    """Evaluate PostgreSQL ln(numeric) over BIGNUMERIC on BigQuery.

    LN(NUMERIC) keeps nine decimal places, and FLOAT64 cannot tell 1.000000000000000001
    from 1. BIGNUMERIC holds every NUMERIC and BIGNUMERIC value exactly, and its LN keeps
    38 decimal places. Integer and floating operands use double precision, as in PostgreSQL.
    """
    value = node.this.unnest()
    if isinstance(value, exp.Null):
        return node
    exact = _exact_log_literal(value)
    if exact is not None:
        if exact <= 0 or (isinstance(value, exp.Literal) and value.is_int and exact <= 2**53):
            return node
        from shared.sqlglot_compat import bigquery_exact_decimal_type
        if bigquery_exact_decimal_type(exact) is None:
            return node   # beyond BIGNUMERIC's range or 38 places: BigQuery's own LN
        with localcontext(Context(prec=80)):
            token = format(exact.normalize(), "f")
        # The decimal text, so the literal never passes through FLOAT64.
        operand = exp.cast(exp.Literal.string(token), "BIGDECIMAL")
    elif (decimal_column := _log_decimal_column(value, "bigquery")) is not None:
        # The column without a lossless decimal cast that BigQuery would narrow to NUMERIC.
        operand = exp.cast(decimal_column[0].copy(), "BIGDECIMAL")
    elif value.type is not None and value.type.is_type("decimal", "bigdecimal"):
        operand = exp.cast(node.this.copy(), "BIGDECIMAL")
    else:
        # Integer, floating or unknown operand: BigQuery's own LN (double precision for numbers
        # that are not decimals), the representation difference the owner accepts (6 Dec 2026).
        return node
    result = exp.Ln(this=operand)
    if not operand.is_number:
        result.type = exp.DataType.build("BIGDECIMAL")
    return result


def _bigquery_extremum(node: exp.Greatest | exp.Least) -> exp.Expression:
    args = list(node.iter_expressions())
    explicit_collation = node.find(exp.Collate) is not None
    if len(args) == 1 and not explicit_collation:
        return args[0].copy()
    if len(args) > 1 and not has_repeatable_arguments(node):
        _refuse("bigquery", f"{node.sql_name()} with arguments that cannot safely be evaluated twice")
    kinds = [arg.unnest().type for arg in args if not isinstance(arg.unnest(), exp.Null)]
    binary_text = explicit_collation or any(kind and kind.this in exp.DataType.TEXT_TYPES for kind in kinds)
    temporal_type = None
    if binary_text:
        args = _bigquery_binary_extremum_args(args, node.sql_name())
        if not _bigquery_extremum_result_has_local_collation(node):
            _refuse("bigquery", f"{node.sql_name()} with pg_catalog.ucs_basic collation in this expression")
    elif any(kind is None or not (
        kind.this in exp.DataType.NUMERIC_TYPES | exp.DataType.TEMPORAL_TYPES
        or kind.is_type("boolean", "binary", "varbinary", "null")
    ) for kind in kinds):
        _refuse("bigquery", f"{node.sql_name()} without proven comparable types and collation")
    elif any(kind.this in exp.DataType.TEMPORAL_TYPES for kind in kinds):
        args, temporal_type = _temporal_extremum_args(args, node.sql_name(), "bigquery")
    elif isinstance(node, exp.Least) and any(kind.this in exp.DataType.FLOAT_TYPES for kind in kinds):
        # BigQuery LEAST propagates NaN, which PostgreSQL orders last.
        _refuse("bigquery", "LEAST without proven non-floating arguments")
    if len(args) == 1:
        result = args[0]
    else:
        # Substituting any existing non-NULL argument for each NULL keeps the
        # common type and the extremum. When all are NULL they stay NULL.
        fallback = exp.Coalesce(this=args[0].copy(), expressions=[arg.copy() for arg in args[1:]])
        filled = [exp.Coalesce(this=arg.copy(), expressions=[fallback.copy()]) for arg in args]
        result = type(node)(this=filled[0], expressions=filled[1:])
    if binary_text:
        result.meta["bigquery_binary_extremum"] = True
    if temporal_type is not None:
        result.type = temporal_type
    return result


def _date_subtraction(node: exp.Sub, dialect: str) -> exp.Expression:
    left, right = (operand.unnest().type for operand in (node.this, node.expression))
    if all(kind is not None and kind.is_type("date") for kind in (left, right)):
        result = exp.DateDiff(this=node.this.copy(), expression=node.expression.copy(), unit=exp.Var(this="DAY"))
        result.type = exp.DataType.build("INT")
        return result
    if all(kind is None or kind.is_type("date", "unknown", "null") for kind in (left, right)):
        _refuse(dialect, "subtraction with unresolved operand types. Cast both operands to their intended types")
    return node


def _decimal_shape(kind: exp.DataType) -> tuple[int, int] | None:
    params = [param.this for param in kind.expressions]
    if 1 <= len(params) <= 2 and all(isinstance(p, exp.Literal) and p.is_int for p in params):
        precision = int(params[0].this)
        scale = int(params[1].this) if len(params) == 2 else 0
        if 1 <= precision <= 1000 and 0 <= scale <= precision:
            return precision, scale
    return None


def _fractional_digits(value: Decimal) -> int:
    _, digits, exponent = value.as_tuple()
    # Ignore trailing zeros without rounding the literal to the decimal context.
    for digit in reversed(digits):
        if digit:
            break
        exponent += 1
    return max(0, -exponent)


def _exact_log_literal(value: exp.Expression, *, dialect: str | None = None) -> Decimal | None:
    """The exact value of a numeric literal, or of a decimal cast of one, as PostgreSQL reads it.

    A typed cast rounds as PostgreSQL's does. One that overflows its type is refused for
    ``dialect``, as PostgreSQL refuses it, or gives None without one.
    """
    literal = value
    if isinstance(value, exp.Cast) and value.to.is_type("decimal"):
        literal = value.this.unnest()
    if not isinstance(literal, exp.Literal) or (literal is value and not literal.is_number):
        return None
    # Decimal accepts spellings (for example underscores) PostgreSQL
    # NUMERIC input does not accept on all supported versions.
    token = literal.this.strip(" \t\r\n\f\v")
    if not re.fullmatch(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?", token):
        return None
    try:
        exact = Decimal(token)
    except InvalidOperation:
        return None
    if literal is not value and value.to.expressions:
        shape = _decimal_shape(value.to)
        if shape is None:
            return None
        precision, scale = shape
        if not exact or exact.adjusted() < precision - scale:
            # The cast rounds half away from zero to its scale, as PostgreSQL's does.
            with localcontext(Context(prec=precision + 2)):
                exact = exact.quantize(Decimal(1).scaleb(-scale), rounding=ROUND_HALF_UP)
        if exact and exact.adjusted() >= precision - scale:
            # PostgreSQL's numeric field overflow, including a carry from rounding.
            if dialect is not None:
                _refuse(dialect, "LOG with an out-of-range numeric cast literal")
            return None
    return exact


def _floating_log_literal(exact: Decimal) -> exp.Expression | None:
    """A binary64 literal for a value inside binary64's normal range."""
    approximate = float(exact)
    if not float_info.min <= approximate <= float_info.max:
        return None
    # Scientific notation selects binary64 without an intervening DECIMAL.
    return exp.Literal.number(format(approximate, ".16e"))


def _bigquery_log_literal(exact: Decimal) -> exp.Expression | None:
    """A BIGNUMERIC literal for a value BIGNUMERIC holds exactly."""
    if exact <= 0 or exact.adjusted() >= 38 or _fractional_digits(exact) > 38:
        return None
    with localcontext(Context(prec=80)):
        token = format(exact.normalize(), "f")
    # NUMERIC can round the logarithm to zero; BIGNUMERIC keeps 38 places.
    return exp.cast(exp.Literal.string(token), "BIGDECIMAL")


def _log_decimal_column(
    value: exp.Expression, dialect: str, cast_errors: list[exp.If] | None = None,
) -> tuple[exp.Expression, tuple[int, int] | None] | None:
    """A physical decimal column, or a decimal cast of one, and the bounds of its values.

    A lossless cast is stripped. With ``cast_errors``, a cast that rounds or narrows the
    column is kept as an explicit rounding with an overflow guard, and the bounds are those
    of the rounded values. The bounds are None for a column whose declaration does not
    state them.
    """
    column = value.this.unnest() if isinstance(value, exp.Cast) else value
    if not isinstance(column, exp.Column) or not column.meta.get("declared_source_column"):
        return None
    kind = column.type
    if kind is None or not kind.is_type("decimal", "bigdecimal"):
        return None
    shape = _decimal_shape(kind)
    if dialect == "bigquery" and kind.is_type("decimal") and not kind.expressions:
        native = numeric_column_shape("NUMERIC", dialect)
        shape = (native.precision, native.scale)
    if isinstance(value, exp.Cast):
        if not value.to.is_type("decimal"):
            return None
        if value.to.expressions:
            cast_shape = _decimal_shape(value.to)
            if shape is None or cast_shape is None:
                return None
            if not (shape[1] <= cast_shape[1] and shape[0] - shape[1] <= cast_shape[0] - cast_shape[1]):
                if cast_errors is None or isinstance(value, exp.TryCast):
                    return None
                rounded = _log_decimal_rounding(column, shape, cast_shape, dialect, cast_errors)
                # Integer digits: the column's, plus a carry where rounding happens, within the cast's.
                digits = min(shape[0] - shape[1] + (shape[1] > cast_shape[1]), cast_shape[0] - cast_shape[1])
                return rounded, (digits + cast_shape[1], cast_shape[1])
    return column, shape


def row_dependent_error(value: exp.Expression, message: exp.Literal, dtype: str) -> exp.Expression:
    """An error raised for the rows that reach it, on targets without one.

    The message cast to ``dtype`` is an invalid conversion, which raises even
    where the engine turns arithmetic overflow into NULL. It depends on
    ``value`` so the target cannot fold it into an error for every row, and
    row values stay out of the message."""
    invalid_text = exp.Case(ifs=[exp.If(
        this=exp.Is(this=value.copy(), expression=exp.Null()),
        true=exp.Null(),
    )], default=message)
    return exp.cast(invalid_text, dtype)


def _log_rounded(
    source: exp.Expression, shape: tuple[int, int] | None, decimals: int, dialect: str, what: str,
) -> exp.Expression:
    """ROUND half away from zero, with room for the carry where ROUND keeps the input's type."""
    converted = source.copy()
    if dialect == "bigquery":
        # Native NUMERIC and BIGNUMERIC have exact half-away-from-zero
        # rounding, including when the physical declaration has no scale.
        return exp.Round(this=exp.cast(converted, "BIGDECIMAL"), decimals=exp.Literal.number(decimals))
    if shape is None or shape[0] > 38:
        _refuse(dialect, f"LOG with an unproven {what} input")
    precision, scale = shape
    if scale <= decimals:
        return converted
    if dialect in {"redshift", "tsql"}:
        # ROUND keeps the input's precision and scale on these
        # targets. Leave room for a carry before checking width.
        if precision == 38:
            _refuse(dialect, f"LOG with an unproven {what} input")
        converted = exp.cast(converted, f"DECIMAL({precision + 1}, {scale})")
    return exp.Round(this=converted, decimals=exp.Literal.number(decimals))


def _log_cast_guard(
    source: exp.Expression, converted: exp.Expression, low: exp.Expression, high: exp.Expression,
    message: str, dialect: str,
) -> exp.If:
    """Fail a row whose converted value is outside [low, high], before LOG sees it."""
    text = exp.Literal.string(message)
    if dialect in {"spark", "bigquery"}:
        error = exp.Anonymous(this="RAISE_ERROR" if dialect == "spark" else "ERROR", expressions=[text])
    else:
        error = row_dependent_error(source, text, "DOUBLE")
    return exp.If(
        this=exp.or_(
            exp.LT(this=converted.copy(), expression=low),
            exp.GT(this=converted.copy(), expression=high),
        ),
        true=error,
    )


def _log_decimal_rounding(
    column: exp.Column, shape: tuple[int, int], cast_shape: tuple[int, int], dialect: str,
    cast_errors: list[exp.If],
) -> exp.Expression:
    """PostgreSQL's NUMERIC(p, s) cast of a decimal column: round to s places, refuse overflow."""
    precision, scale = cast_shape
    converted = _log_rounded(column, shape, scale, dialect, "numeric cast")
    # A carry adds an integer digit only when rounding happened.
    if shape[0] - shape[1] + (shape[1] > scale) > precision - scale:
        # The largest NUMERIC(precision, scale) value written at the converted value's scale:
        # an equal limit for those values, with fewer digits than the column. It is built from
        # its digits, as Decimal arithmetic would round it to the 28-digit default context, and
        # typed as an exact decimal: BigQuery reads an untyped decimal literal as FLOAT64.
        kept = min(shape[1], scale)
        largest = format(Decimal((0, (9,) * (precision - scale + kept), -kept)), "f")
        cast_errors.append(_log_cast_guard(
            column, converted, exact_decimal_literal(f"-{largest}"), exact_decimal_literal(largest),
            "numeric field overflow in LOG argument", dialect,
        ))
    return converted


def _log_integer_cast(
    cast: exp.Cast, dialect: str, cast_errors: list[exp.If],
) -> exp.Expression:
    source = cast.this.unnest()
    bits = _POSTGRES_INTEGER_BITS.get(cast.to.this)
    if not bits or isinstance(cast, exp.TryCast):
        _refuse(dialect, "LOG with an unproven integer cast")
    if isinstance(source, exp.Null):
        return source.copy()
    bound = 2 ** (bits - 1)
    exact = _exact_log_literal(source) if isinstance(source, exp.Literal) else None
    # Fold only exact numeric spellings in the bounded source numeric range.
    if exact is not None and exact.adjusted() < 38 and exact.as_tuple().exponent >= -38:
        rounded = exact.to_integral_value(rounding=ROUND_HALF_UP)
        if -bound <= rounded < bound:
            return exp.Literal.number(str(int(rounded)))
        _refuse(dialect, "LOG with an out-of-range integer cast literal")

    if not isinstance(source, exp.Column) or not source.meta.get("declared_source_column") or source.type is None:
        _refuse(dialect, "LOG with an unproven integer cast input")
    source_bits = _POSTGRES_INTEGER_BITS.get(source.type.this)
    if dialect not in {"bigquery", "snowflake"} and source_bits is not None and source_bits <= bits:
        return source.copy()

    converted = source.copy()
    if source_bits is None:
        if not (source.type.is_type("decimal") or dialect == "bigquery" and source.type.is_type("bigdecimal")):
            _refuse(dialect, "LOG with an unproven integer cast input")
        shape = _decimal_shape(source.type) if source.type.expressions else None
        if dialect != "bigquery" and shape is None:
            _refuse(dialect, "LOG with an unproven integer cast input")
        converted = _log_rounded(source, shape, 0, dialect, "integer cast")
    cast_errors.append(_log_cast_guard(
        source, converted, exp.Literal.number(-bound), exp.Literal.number(bound - 1),
        "integer out of range in LOG argument", dialect,
    ))
    return exp.Cast(this=converted, to=cast.to.copy())


def _log_error_within_tolerance(base: float, operand: float, dialect: str) -> bool:
    """Whether the source's LOG(base, operand) stays within the accepted absolute error.

    ``base`` is the smallest |ln b| and ``operand`` the largest |ln x| the arguments can
    take. Each logarithm is off by at most ``unit`` * (1 + |ln|) after the argument is
    converted and evaluated, so the quotient is off by at most
    unit * ((1 + 2|ln x|) / |ln b| + |ln x| (1 + |ln b|) / ln(b)^2), division included.
    ``unit`` is 2^-51, twice binary64's rounding of a conversion and of LN together, or
    10^-38 for BIGNUMERIC's exact inputs and 38-place logarithms on BigQuery.
    """
    unit = 1e-38 if dialect == "bigquery" else 2.0**-51
    if base < 1e-30:
        return False
    return unit * ((1 + 2 * operand) / base + operand * (1 + base) / base**2) < _LOG_ABSOLUTE_ERROR


def _log_magnitude(shape: tuple[int, int] | None, *, base: bool) -> float | None:
    """The smallest |ln b| of a base other than 1, or the largest |ln x| of an operand, of a decimal type."""
    if base:
        # The values nearest 1 are 1 +/- 10^-scale; ln(1 + d) is the nearer.
        return None if shape is None else math.log1p(10.0 ** -shape[1])
    # Up to 10^(precision - scale) and down to 10^-scale; a declaration without
    # bounds holds at most 38 digits, or BIGNUMERIC's range on BigQuery.
    return _LN10 * (39 if shape is None else max(shape[0] - shape[1], shape[1]))


def _log_operand(
    operand: exp.Expression, dialect: str, *, base: bool, allow_float: bool = False,
    cast_errors: list[exp.If],
) -> tuple[exp.Expression, float | None]:
    """The argument the source evaluates, and its logarithm bound (see _log_magnitude).

    The bound is None for a NULL argument, which makes LOG NULL.
    """
    value = operand.unnest()
    if isinstance(value, exp.Null):
        return operand.copy(), None
    integer_magnitude = math.log(2) if base else 64 * math.log(2)
    if isinstance(value, exp.Cast) and value.to.this in exp.DataType.INTEGER_TYPES:
        converted = _log_integer_cast(value, dialect, cast_errors)
        if isinstance(converted, exp.Null):
            return converted, None
        if isinstance(converted, exp.Literal):
            integer_magnitude = math.log(max(abs(int(converted.this)), 1))
        return exp.cast(converted, "BIGDECIMAL" if dialect == "bigquery" else "DOUBLE"), integer_magnitude
    if any(cast.to.this in exp.DataType.INTEGER_TYPES for cast in value.find_all(exp.Cast)):
        _refuse(dialect, "LOG with an unproven nested integer cast")
    if (
        isinstance(value, exp.Cast)
        and value.to.is_type("decimal")
        and isinstance(value.this.unnest(), exp.Null)
        and (not value.to.expressions or _decimal_shape(value.to) is not None)
    ):
        return exp.Null(), None
    exact = _exact_log_literal(value, dialect=dialect)
    if exact is not None and exact > 0:
        with localcontext(Context(prec=60)):
            magnitude = float(abs(exact.ln()))
        if isinstance(value, exp.Literal) and value.is_int and (2 if base else 1) <= exact <= 2**53:
            return operand.copy(), magnitude
        literal = _bigquery_log_literal if dialect == "bigquery" else _floating_log_literal
        if (lowered := literal(exact)) is not None:
            return lowered, magnitude
    decimal_column = _log_decimal_column(value, dialect, cast_errors)
    if decimal_column is not None:
        column, shape = decimal_column
        # BigQuery's BIGNUMERIC holds every value of a source decimal column. Elsewhere a
        # source decimal has at most 38 digits, inside binary64's normal range.
        magnitude = _log_magnitude(shape, base=base)
        if dialect == "bigquery":
            if magnitude is not None and (not base or shape[0] - shape[1] <= 38):
                return exp.cast(column.copy(), "BIGDECIMAL"), magnitude
        elif magnitude is not None and (shape is None or shape[0] <= 38):
            return exp.cast(column.copy(), "DOUBLE"), magnitude
    declared = isinstance(value, (exp.Cast, exp.Count)) or value.meta.get("declared_source_column")
    if value.type is not None and declared:
        if value.type.this in exp.DataType.INTEGER_TYPES:
            converted = operand.copy() if dialect == "bigquery" else exp.cast(operand.copy(), "DOUBLE")
            return converted, integer_magnitude
        if allow_float and value.type.this in exp.DataType.FLOAT_TYPES and isinstance(value, (exp.Column, exp.Cast)):
            # Down to binary64's smallest subnormal value.
            return exp.cast(operand.copy(), "DOUBLE"), 745.0
    _refuse(dialect, "LOG with unproven numeric precision for its " + ("base" if base else "operand"))


def _spark_logarithm(logarithm: exp.Log) -> exp.Expression:
    base, value = logarithm.this.unnest(), logarithm.expression.unnest()
    if isinstance(base, exp.Null) or isinstance(value, exp.Null):
        return logarithm
    dynamic = [arg for arg in (base, value) if not isinstance(arg, exp.Literal)]
    if not dynamic:
        return logarithm
    if not has_repeatable_arguments(logarithm):
        _refuse("spark", "LOG with arguments that cannot safely be evaluated twice")

    # PostgreSQL LOG is strict. A NULL input wins even if the other input
    # is outside the domain. Spark LOG instead returns NULL for invalid
    # values, so make those rows fail before a surrounding aggregate runs.
    null_inputs = [exp.Is(this=arg.copy(), expression=exp.Null()) for arg in dynamic]
    nonpositive = [exp.LTE(this=arg.copy(), expression=exp.Literal.number(0)) for arg in dynamic]
    branches = [
        exp.If(this=exp.or_(*null_inputs), true=exp.Null()),
        exp.If(this=exp.or_(*nonpositive), true=exp.Anonymous(
            this="RAISE_ERROR", expressions=[exp.Literal.string("cannot take logarithm of zero or a negative number")],
        )),
    ]
    if not isinstance(base, exp.Literal):
        branches.append(exp.If(
            this=exp.EQ(this=base.copy(), expression=exp.Literal.number(1)),
            true=exp.Anonymous(this="RAISE_ERROR", expressions=[exp.Literal.string("division by zero")]),
        ))
    return exp.Case(ifs=branches, default=logarithm)


def _redshift_logarithm(logarithm: exp.Log) -> exp.Expression:
    # LOG itself is leader-node-only. LN of double precision runs on compute
    # nodes, including on user tables read by queries and materializations.
    args = (logarithm.this.unnest(), logarithm.expression.unnest())
    if any(isinstance(arg, exp.Null) for arg in args):
        return exp.cast(exp.Null(), "DOUBLE")
    if not has_repeatable_arguments(logarithm):
        _refuse("redshift", "LOG with arguments that cannot safely be evaluated twice")
    base, value = (exp.Ln(this=exp.cast(arg.copy(), "DOUBLE")) for arg in args)
    quotient = exp.Div(this=value, expression=base)
    nullable = [arg for arg in args if not isinstance(arg, exp.Literal)]
    if not nullable:
        return quotient
    # A NULL operand makes LOG strict even if the other would fail in LN.
    return exp.Case(ifs=[exp.If(
        this=exp.or_(*(exp.Is(this=arg.copy(), expression=exp.Null()) for arg in nullable)),
        true=exp.Null(),
    )], default=quotient)


def _logarithm(node: exp.Log, dialect: str) -> exp.Expression:
    base = node.this if node.expression is not None else exp.Literal.number(10)
    operand = node.expression if node.expression is not None else node.this
    if dialect == "tsql":
        unwrapped = base.unnest()
        if not (isinstance(unwrapped, exp.Null) or (
            isinstance(unwrapped, exp.Literal) and unwrapped.is_int and 1 < int(unwrapped.this) <= 2**31 - 1
        )):
            _refuse(dialect, "LOG with a base other than a supported integer literal")
    cast_errors: list[exp.If] = []
    if dialect in _LOG_DIALECTS:
        base, base_magnitude = _log_operand(base, dialect, base=True, cast_errors=cast_errors)
        # A floating argument would coerce a BigQuery decimal base to FLOAT64.
        # Spark's two-argument guard covers the finite PostgreSQL numeric overload.
        operand, operand_magnitude = _log_operand(
            operand, dialect, base=False, allow_float=dialect not in {"bigquery", "spark"} or node.expression is None,
            cast_errors=cast_errors,
        )
        # A base near 1 magnifies every rounding of the operand, so the two are judged together.
        if base_magnitude is not None and operand_magnitude is not None and not _log_error_within_tolerance(
            base_magnitude, operand_magnitude, dialect,
        ):
            _refuse(dialect, "LOG with unproven numeric precision for its base")
    logarithm = exp.Log(this=base.copy(), expression=operand.copy())
    if cast_errors and any(isinstance(arg.unnest(), exp.Null) for arg in (base, operand)):
        # PostgreSQL folds a literal NULL in a strict call at planning time.
        return exp.cast(exp.Null(), "BIGDECIMAL" if dialect == "bigquery" else "DOUBLE")
    if dialect == "spark":
        result = _spark_logarithm(logarithm)
    elif dialect == "redshift":
        result = _redshift_logarithm(logarithm)
    else:
        result = logarithm
    if not cast_errors:
        return result
    # Casts are evaluated before strict LOG null/domain handling on runtime
    # rows. Keep the guard outside LOG so bad rows cannot disappear in SUM.
    if isinstance(result, exp.Case):
        result.set("ifs", cast_errors + result.args["ifs"])
        return result
    return exp.Case(ifs=cast_errors, default=result)


def _tsql_unicode_text(value: exp.Expression) -> exp.Expression:
    from shared.sqlglot_compat import postgres_text_literal

    # N-prefixed literals survive the database code page. Unicode LIKE also
    # compares trailing spaces, which the non-Unicode form ignores.
    def unicode_literal(node: exp.Expression) -> exp.Expression:
        node = postgres_text_literal(node)
        if isinstance(node, exp.Literal) and node.is_string:
            return exp.National(this=node.this)
        return node

    # Convert before applying a collation so VARCHAR columns retain their
    # original code page, and REPLACE cannot truncate an expanded pattern.
    return exp.cast(value.copy().transform(unicode_literal, copy=False), "NVARCHAR(MAX)", dialect="tsql")


# SQL Server's bounded national types hold at most 4,000 UTF-16 code units.
_TSQL_NATIONAL_LENGTH = 4000


def _tsql_text_cast(node: exp.Cast) -> exp.Expression:
    """Keep a PostgreSQL text cast Unicode, and its length in characters, on SQL Server.

    PostgreSQL text is Unicode. SQL Server's CHAR, VARCHAR and VARCHAR(MAX), which SQLGlot
    writes for them, use the database code page and turn other characters into '?', so the
    value becomes NVARCHAR(MAX), with string literals written N'...'. Bare VARCHAR is
    unbounded (30 in a SQL Server cast) and bare CHAR is one character.

    A PostgreSQL length counts characters, but NCHAR(n) and NVARCHAR(n) count UTF-16 code
    units, where a character outside the Basic Multilingual Plane takes two. So the whole
    value is kept, character(n) pads it with n spaces, and LEFT keeps n characters. LEFT
    counts characters only under a supplementary-character (SC) collation, and COLLATE
    would change how the result compares, so LEFT keeps the value's own collation and is
    given the number of code units the first n characters take where that collation counts
    code units. The probe, the one character U+1F600 joined to none of the value, takes the
    value's collation and has length 1 only under an SC collation. The value is read more than once, so a random value or UUID,
    whose text is ASCII and needs no count, is the only value that may change between reads.
    """
    kind = node.to
    params = kind.expressions
    fixed = kind.this in (exp.DataType.Type.CHAR, exp.DataType.Type.BPCHAR)
    if not params and kind.this != exp.DataType.Type.CHAR:
        return _tsql_unicode_text(node.this)
    length = params[0].this if len(params) == 1 else exp.Literal.number(1) if not params else None
    if not (isinstance(length, exp.Literal) and length.is_int):
        _refuse("tsql", f"text cast to {kind.sql(dialect='postgres')}")
    size = exp.Literal.number(int(length.this))
    text = _tsql_unicode_text(node.this)
    if fixed:
        spaces = exp.Anonymous(this="REPLICATE", expressions=[_tsql_unicode_text(exp.Literal.string(" ")), size])
        text = exp.Add(this=text, expression=spaces)
    value = node.this.unnest()
    if isinstance(value, exp.Uuid) or (isinstance(value, exp.Func) and FUNCTIONS_BY_NAME.get(
        mathematical_function_name(value), {},
    ).get("volatile")):
        keep: exp.Expression = size.copy()
    elif has_volatile_mathematics(value) or value.find(exp.Uuid):
        _refuse("tsql", "bounded text cast of a value that changes on each evaluation")
    else:
        nothing = exp.Left(this=text.copy(), expression=exp.Literal.number(0))
        probe = exp.Add(this=exp.National(this="\U0001F600"), expression=nothing)
        counted = exp.Collate(
            this=exp.Paren(this=text.copy()), expression=exp.Var(this=_TSQL_CHARACTER_COUNT_COLLATION),
        )
        code_units = exp.Div(
            this=exp.Anonymous(this="DATALENGTH", expressions=[exp.Left(this=counted, expression=size.copy())]),
            expression=exp.Literal.number(2), typed=True,
        )
        keep = exp.Case(ifs=[exp.If(
            this=exp.EQ(this=exp.Length(this=probe), expression=exp.Literal.number(1)), true=size.copy(),
        )], default=code_units)
    result = exp.Left(this=text, expression=keep)
    # n characters take at most 2n code units; a bounded type keeps the column out of MAX storage.
    if 2 * int(length.this) <= _TSQL_NATIONAL_LENGTH:
        return exp.cast(result, f"NVARCHAR({2 * int(length.this)})", dialect="tsql")
    return result


def _constant_text(node: exp.Expression) -> str | None:
    """The text of a literal, or of CONCAT and REPLACE over literals; None for anything else."""
    from shared.sqlglot_compat import postgres_text_literal

    node = postgres_text_literal(node.unnest())
    if isinstance(node, exp.Literal) and node.is_string:
        return node.this
    if isinstance(node, exp.Concat):
        parts = [_constant_text(part) for part in node.expressions]
        return None if None in parts else "".join(parts)
    if isinstance(node, exp.Replace) and node.args.get("replacement") is not None:
        text, old, new = (_constant_text(node.args[key]) for key in ("this", "expression", "replacement"))
        # PostgreSQL leaves the text unchanged when there is nothing to search for.
        return None if None in (text, old, new) else (text.replace(old, new) if old else text)
    return None


def _tsql_literal_like_pattern(pattern: str, escape_char: str) -> tuple[str, bool]:
    if not escape_char:
        return pattern.replace("[", "[[]"), "_" in pattern
    # Consume PostgreSQL escapes before quoting literals for SQL Server.
    chars = iter(pattern)
    parts = []
    has_underscore = False
    for char in chars:
        if char == escape_char:
            char = next(chars, None)
            if char is None:
                _refuse("tsql", "LIKE with a pattern ending in its escape character")
            parts.append(_TSQL_LIKE_LITERALS.get(char, char))
        else:
            has_underscore |= char == "_"
            parts.append("[[]" if char == "[" else char)
    return "".join(parts), has_underscore


def _tsql_like_character_guard(
    value: exp.Expression, source_value: exp.Expression, *, dynamic_pattern: exp.Expression | None,
) -> exp.Expression:
    """Refuse a match when binary LIKE could count one character as two."""
    source_value = source_value.unnest()
    if isinstance(source_value, exp.Null):
        return value
    if isinstance(source_value, exp.Literal) and source_value.is_string:
        if all(ord(char) <= 0xFFFF for char in source_value.this):
            return value
        if dynamic_pattern is None:
            _refuse("tsql", "LIKE '_' on text with supplementary Unicode characters")
    elif not isinstance(source_value, exp.Column):
        _refuse("tsql", "LIKE '_' without a literal or column to check Unicode character width")

    # LEN in a supplementary-aware collation counts code points. Append a
    # nonblank character so LEN includes trailing spaces in the comparison.
    padded = exp.Add(this=value.copy(), expression=exp.National(this="x"))
    code_points = exp.Anonymous(this="LEN", expressions=[
        exp.Collate(this=exp.Paren(this=padded), expression=exp.Var(this=_TSQL_CHARACTER_COUNT_COLLATION)),
    ])
    byte_count = exp.Anonymous(this="DATALENGTH", expressions=[value.copy()])
    unsafe = exp.GT(
        this=exp.Add(this=byte_count, expression=exp.Literal.number(2)),
        expression=exp.Mul(this=code_points, expression=exp.Literal.number(2)),
    )
    error_input = value
    if dynamic_pattern is not None:
        contains_underscore = exp.Anonymous(this="CHARINDEX", expressions=[
            exp.National(this="_"), dynamic_pattern.copy(),
        ])
        unsafe = exp.and_(unsafe, exp.GT(this=contains_underscore, expression=exp.Literal.number(0)))
        error_input = dynamic_pattern

    # A row-dependent conversion error aborts the statement even with
    # ANSI_WARNINGS OFF. Returning NULL could silently drop rows.
    invalid = exp.Case(ifs=[exp.If(
        this=exp.Is(this=error_input.copy(), expression=exp.Null()), true=exp.Null(),
    )], default=exp.National(this="PostgreSQL LIKE '_' cannot match supplementary Unicode on SQL Server"))
    error = exp.cast(exp.cast(invalid, "INT"), "NVARCHAR(MAX)", dialect="tsql")
    return exp.Case(ifs=[exp.If(this=unsafe, true=error)], default=value)


def _tsql_like(node: exp.Like | exp.ILike, escape: exp.Expression | None) -> exp.Expression:
    from shared.sqlglot_compat import postgres_text_literal

    if isinstance(node, exp.ILike):
        _refuse("tsql", "ILIKE with locale-dependent case folding")
    escape_char = "\\"
    if escape is not None:
        escape = postgres_text_literal(escape.unnest())
        if (not isinstance(escape, exp.Literal) or not escape.is_string
                or len(escape.this) > 1 or escape.this == "\x00"):
            _refuse("tsql", "LIKE without a literal escape of zero or one character")
        escape_char = escape.this

    pattern = postgres_text_literal(node.expression.unnest())
    value = _tsql_unicode_text(node.this)
    if isinstance(pattern, exp.Literal) and pattern.is_string:
        text, has_underscore = _tsql_literal_like_pattern(pattern.this, escape_char)
        if "\x00" in text or len(text.encode("utf-16-le")) > 8000:
            _refuse("tsql", "LIKE with a pattern outside the SQL Server Unicode limit")
        if has_underscore:
            value = _tsql_like_character_guard(value, postgres_text_literal(node.this.unnest()), dynamic_pattern=None)
        pattern = exp.National(this=text)
    elif isinstance(pattern, exp.Null):
        pattern = exp.cast(pattern.copy(), "NVARCHAR(MAX)", dialect="tsql")
    elif escape_char == "":
        if not isinstance(pattern, exp.Column):
            _refuse("tsql", "LIKE with a dynamic pattern that is not a text column")
        # ESCAPE '' leaves every underscore active and every backslash
        # literal. Use a binary collation for both REPLACE and CHARINDEX.
        pattern_text = exp.Collate(this=_tsql_unicode_text(pattern), expression=exp.Var(this=_TSQL_LIKE_COLLATION))
        value = _tsql_like_character_guard(
            value, postgres_text_literal(node.this.unnest()), dynamic_pattern=pattern_text,
        )
        pattern = exp.Replace(
            this=pattern_text,
            expression=exp.National(this="["), replacement=exp.National(this="[[]"),
        )
    else:
        _refuse("tsql", "LIKE with a dynamic pattern and an active escape. Use a literal pattern")

    result = node.copy()
    result.set("this", exp.Collate(this=value, expression=exp.Var(this=_TSQL_LIKE_COLLATION)))
    result.set("expression", pattern)
    return result


def postgres_binary_literal(value: bytes) -> exp.Decode:
    """Represent a binary value in PostgreSQL-canonical SQL."""
    return exp.Decode(this=exp.Literal.string(value.hex()), charset=exp.Literal.string("hex"))


def _decode_hex_literal(node: exp.Decode, dialect: str) -> exp.Expression:
    """Lower PostgreSQL's binary hex literal through SQLGlot's target AST."""
    value, encoding = node.this, node.args.get("charset")
    if not (isinstance(encoding, exp.Literal) and encoding.is_string and encoding.this == "hex"
            and isinstance(value, exp.Literal) and value.is_string
            and re.fullmatch(r"(?:[0-9a-fA-F]{2})*", value.this)):
        return node
    if dialect == "tsql":
        return exp.Convert(this=exp.DataType.build("VARBINARY(MAX)", dialect="tsql"),
                           expression=value.copy(), style=exp.Literal.number(2))
    if dialect == "redshift":
        return exp.Anonymous(this="TO_VARBYTE", expressions=[value.copy(), encoding.copy()])
    return exp.Unhex(this=value.copy())


def lower_ordered_set_percentiles(tree: exp.Expression, dialect: str) -> exp.Expression:
    """Keep an exact ordered-set percentile exact, or refuse it, for ``dialect``.

    SQLGlot writes Spark's PercentileCont as the approximate PERCENTILE_APPROX;
    Spark's exact native PERCENTILE is its Quantile node. SQL Server has only
    the analytic (OVER) form, so its aggregate form is refused rather than
    sent. Redshift documents two limits on its sort-based aggregates within
    one SELECT: they must all share one ORDER BY, and they cannot be combined
    with a DISTINCT aggregate such as COUNT(DISTINCT x). A SELECT breaking
    either is refused; separate SELECTs (subqueries, UNION branches) are
    judged independently, and SELECT DISTINCT is not a DISTINCT aggregate.
    STRING_AGG, Redshift's other sort-based aggregate, is refused for
    Redshift by the serving renderer. The serving and the materialisation
    renderers both call this.
    """
    if dialect == "redshift":
        orderings: dict[int, set[str]] = {}
        for node in tree.find_all(exp.WithinGroup):
            if isinstance(node.parent, exp.Window):
                continue
            scope = node.find_ancestor(exp.Select)
            orderings.setdefault(id(scope), set()).add(node.expression.sql(dialect="postgres"))
        if any(len(found) > 1 for found in orderings.values()):
            raise PostgresFunctionUnavailable(
                "Median and percentile over different expressions in one query are "
                "not supported by the database. Query or materialise them separately."
            )
        if orderings and any(
            node.arg_key == "this"
            and isinstance(node.parent, exp.AggFunc)
            and not isinstance(node.parent.parent, exp.Window)
            and id(node.find_ancestor(exp.Select)) in orderings
            for node in tree.find_all(exp.Distinct)
        ):
            raise PostgresFunctionUnavailable(
                "Median and percentile together with a distinct aggregate such as "
                "COUNT(DISTINCT ...) in one query are not supported by the database. "
                "Query or materialise them separately."
            )
        return tree
    if dialect == "spark":
        def exact_percentile(node: exp.Expression) -> exp.Expression:
            if not (isinstance(node, exp.WithinGroup) and isinstance(node.this, exp.PercentileCont)):
                return node
            ordered = node.expression.expressions if isinstance(node.expression, exp.Order) else []
            if len(ordered) != 1:
                raise PostgresFunctionUnavailable(
                    "Median and percentile are not supported by the database for this query shape."
                )
            fraction = node.this.this.copy()
            if ordered[0].args.get("desc"):
                fraction = exp.Sub(this=exp.Literal.number(1), expression=fraction)
            return exp.Quantile(this=ordered[0].this.copy(), quantile=fraction)

        return tree.transform(exact_percentile)
    if dialect == "tsql" and any(
        isinstance(node.this, (exp.PercentileCont, exp.PercentileDisc))
        and not isinstance(node.parent, exp.Window)
        for node in tree.find_all(exp.WithinGroup)
    ):
        raise PostgresFunctionUnavailable("Median and percentile are not supported by the database.")
    return tree


def reject_unsupported_postgres_math(tree: exp.Expression, dialect: str) -> None:
    """Refuse unsupported mathematical forms before target SQL generation."""
    for function in tree.find_all(exp.Func):
        name = mathematical_function_name(function)
        if not has_postgres_math_translation(name, dialect, len(list(function.iter_expressions()))):
            _refuse(dialect, f"{name}() with these arguments")


def _redshift_lowering(lowering, node: exp.Expression) -> exp.Expression:
    from shared.semantic.binding_errors import SemanticBindingError

    try:
        return lowering(node)
    except SemanticBindingError as exc:
        raise PostgresFunctionUnavailable(str(exc)) from exc


def rewrite_postgres_functions(
    tree: exp.Expression, dialect: str, *, schema=None, defer_redshift_expressions: bool = False,
) -> exp.Expression:
    """Lower canonical functions for the serving, preview and build renderers.

    ``defer_redshift_expressions``: the caller applies the Redshift expression
    lowerings itself, in its own order (the serving renderer).
    """
    if dialect in {"postgres", "postgresql"}:
        return tree
    reject_unsupported_postgres_math(tree, dialect)
    from shared.sqlglot_aggregate_filters import lower_aggregate_filters, snowflake_string_aggregate
    from shared.sqlglot_calendar_intervals import calendar_interval_to_dateadd

    tree = lower_aggregate_filters(tree, dialect, schema=schema)
    tree = lower_ordered_set_percentiles(tree, dialect)
    # Collation may reach LIKE through an alias or a nested expression.
    # PostgreSQL collations have no general SQL Server equivalent.
    if dialect == "tsql" and tree.find(exp.Like, exp.ILike) and tree.find(exp.Collate):
        _refuse("tsql", "LIKE with an explicit PostgreSQL collation")
    if dialect == "tsql":
        # A "contains" filter on a parameter escapes the bound value with REPLACE.
        # That is a fixed text once the value is bound, so it is a literal pattern.
        for like in tree.find_all(exp.Like):
            pattern = _constant_text(like.expression)
            if pattern is not None:
                like.set("expression", exp.Literal.string(pattern))
    redshift_expressions = dialect == "redshift" and not defer_redshift_expressions
    if redshift_expressions and tree.find(exp.Extract) is not None:
        from shared.redshift_expressions import lower_fractional_extracts

        # Typing and bucketing below read PostgreSQL's fractional seconds.
        tree = _redshift_lowering(lower_fractional_extracts, tree)
    lower_buckets = redshift_expressions and tree.find(exp.WidthBucket) is not None
    check_log_precision = dialect in _LOG_DIALECTS and tree.find(exp.Log) is not None
    check_extrema = dialect in {"bigquery", "snowflake", "spark"} and tree.find(exp.Least, exp.Greatest) is not None
    check_ln = dialect == "bigquery" and tree.find(exp.Ln) is not None
    if (
        (dialect in {"bigquery", "spark", "tsql"} and tree.find(exp.Sub) is not None)
        or lower_buckets
        or check_extrema
        or (dialect in _CONCAT_TEXT and tree.find(exp.Concat) is not None)
        or check_log_precision
        or check_ln
    ):
        annotate_source_types(
            tree, schema, mark_physical_columns=lower_buckets or check_log_precision or check_extrema or check_ln,
        )

    for node in reversed(list(tree.walk())):
        replacement = node
        if isinstance(node, exp.Log):
            replacement = _logarithm(node, dialect)
        elif lower_buckets and isinstance(node, exp.WidthBucket):
            from shared.redshift_expressions import width_bucket

            replacement = _redshift_lowering(width_bucket, node)
        elif isinstance(node, exp.Decode):
            replacement = _decode_hex_literal(node, dialect)
        elif isinstance(node, exp.IntDiv) and not has_postgres_math_translation("div", dialect, 2):
            # Cast-based lowering can round, overflow or lose significant
            # digits. Native integer division can also narrow a numeric result.
            _refuse(dialect, "div(numeric, numeric) with an exact truncated quotient")
        elif isinstance(node, exp.PercentileDisc) and dialect == "spark":
            _refuse(dialect, "PERCENTILE_DISC with exact discrete ordering")
        elif isinstance(node, exp.ConcatWs) and dialect in {"bigquery", "redshift", "snowflake", "tsql"}:
            _refuse(dialect, "CONCAT_WS with PostgreSQL NULL handling")
        elif isinstance(node, exp.Concat) and (dialect in _CONCAT_TEXT or dialect == "tsql"):
            replacement = _concat(node, dialect)
        elif dialect == "tsql" and isinstance(node, exp.Cast) and node.to.this in _TSQL_CODE_PAGE_TEXT:
            replacement = _tsql_text_cast(node)
        elif isinstance(node, (exp.Greatest, exp.Least)) and dialect == "snowflake":
            replacement = _snowflake_extremum(node)
        elif dialect == "snowflake" and (
                (isinstance(node, exp.Window) and isinstance(node.this, exp.GroupConcat))
                or (isinstance(node, exp.GroupConcat) and not isinstance(node.parent, exp.Window))):
            replacement = snowflake_string_aggregate(node)
        elif isinstance(node, (exp.Greatest, exp.Least)) and dialect == "spark":
            replacement = _spark_extremum(node)
        elif isinstance(node, exp.Ln) and dialect == "bigquery":
            replacement = _bigquery_natural_logarithm(node)
        elif isinstance(node, exp.SplitPart) and dialect == "bigquery" and not has_repeatable_arguments(node):
            # The BigQuery form reads the text and the position more than once.
            _refuse(dialect, "SPLIT_PART with arguments that cannot safely be evaluated twice")
        elif isinstance(node, exp.Rand) and dialect == "tsql" and not list(node.iter_expressions()):
            # SQL Server's unseeded RAND() is one value per query; a per-row seed draws per row
            replacement = exp.Rand(this=exp.Anonymous(this="CHECKSUM", expressions=[exp.Anonymous(this="NEWID")]))
        elif isinstance(node, (exp.Greatest, exp.Least)) and dialect == "bigquery":
            replacement = _bigquery_extremum(node)
        elif isinstance(node, _BIGQUERY_COMPARISONS) and dialect == "bigquery":
            _bigquery_extremum_comparison(node)
        elif isinstance(node, exp.Is) and isinstance(node.expression, exp.Boolean):
            if dialect == "snowflake":
                replacement = exp.NullSafeEQ(this=node.this.copy(), expression=node.expression.copy())
            elif dialect == "tsql":
                _refuse(dialect, "IS TRUE or IS FALSE with three-valued boolean inputs")
        elif (dialect == "tsql" and isinstance(node, exp.Escape)
              and isinstance(node.this, (exp.Like, exp.ILike))):
            replacement = _tsql_like(node.this, node.expression)
        elif isinstance(node, (exp.Like, exp.ILike)) and not isinstance(node.parent, exp.Escape):
            if dialect == "tsql":
                replacement = _tsql_like(node, None)
            elif dialect == "snowflake":
                replacement = exp.Escape(this=node.copy(), expression=exp.Literal.string("\\"))
        elif isinstance(node, (exp.Add, exp.Sub)) and dialect == "redshift":
            replacement = calendar_interval_to_dateadd(node)
        elif isinstance(node, exp.Sub) and dialect in {"bigquery", "spark", "tsql"}:
            replacement = _date_subtraction(node, dialect)
        if replacement is not node:
            if replacement.type is None and node.type is not None:
                replacement.type = node.type.copy()
            if node is tree:
                tree = replacement
            else:
                node.replace(replacement)
    return tree
