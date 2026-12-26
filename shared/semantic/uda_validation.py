"""Static expression validation and the bounded source proof for calculated attributes."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID

from sqlglot import exp
from sqlglot.errors import ErrorLevel, ParseError, TokenError, UnsupportedError

from shared.aggregate_type_mapping import numeric_column_shape
from shared.db.models import ModelColumn, ModelTable, ProjectConnection
from shared.schemas.pydantic_models import (
    UserDefinedAttributeFunctionOption,
    UserDefinedAttributeLiveValidationResult,
)
from shared.semantic.expression_functions import func_name, parse_scalar_expression, unsupported_functions
from shared.semantic.mathematical_functions import (
    FUNCTIONS_BY_NAME,
    MATHEMATICAL_FUNCTIONS,
    has_postgres_math_translation,
)
from shared.semantic.uda_expansion import (
    UdaPhysicalColumns,
    expand_uda_expression,
    normalize_uda_expression_quoting,
    uda_name_conflicts,
    uda_table_qualifier_paths,
)
from shared.sqlglot_compat import parse_single_statement
from shared.type_family import parse_scalar_type

ALLOWED_OUTPUT_TYPES = {"varchar", "integer", "numeric", "date"}
FUNCTION_CATALOG: list[UserDefinedAttributeFunctionOption] = [
    UserDefinedAttributeFunctionOption(
        name="CONCAT",
        signature="CONCAT(value1, value2, ...)",
        template="CONCAT(col_a, col_b)",
        description="Concatenate values into a single string.",
    ),
    UserDefinedAttributeFunctionOption(
        name="UPPER",
        signature="UPPER(value)",
        template="UPPER(col_a)",
        description="Convert text to uppercase.",
    ),
    UserDefinedAttributeFunctionOption(
        name="LOWER",
        signature="LOWER(value)",
        template="LOWER(col_a)",
        description="Convert text to lowercase.",
    ),
    UserDefinedAttributeFunctionOption(
        name="TRIM",
        signature="TRIM(value)",
        template="TRIM(col_a)",
        description="Trim spaces from both sides of text.",
    ),
    UserDefinedAttributeFunctionOption(
        name="LTRIM",
        signature="LTRIM(value)",
        template="LTRIM(col_a)",
        description="Trim spaces from the left side of text.",
    ),
    UserDefinedAttributeFunctionOption(
        name="RTRIM",
        signature="RTRIM(value)",
        template="RTRIM(col_a)",
        description="Trim spaces from the right side of text.",
    ),
    UserDefinedAttributeFunctionOption(
        name="LEFT",
        signature="LEFT(value, count)",
        template="LEFT(col_a, 3)",
        description="Take leftmost characters from text.",
    ),
    UserDefinedAttributeFunctionOption(
        name="RIGHT",
        signature="RIGHT(value, count)",
        template="RIGHT(col_a, 3)",
        description="Take rightmost characters from text.",
    ),
    UserDefinedAttributeFunctionOption(
        name="SUBSTRING",
        signature="SUBSTRING(value, start, length)",
        template="SUBSTRING(col_a, 1, 3)",
        description="Extract substring from text.",
    ),
    UserDefinedAttributeFunctionOption(
        name="LENGTH",
        signature="LENGTH(value)",
        template="LENGTH(col_a)",
        description="Return text length.",
    ),
    UserDefinedAttributeFunctionOption(
        name="REPLACE",
        signature="REPLACE(value, from, to)",
        template="REPLACE(col_a, 'old', 'new')",
        description="Replace substring occurrences.",
    ),
    UserDefinedAttributeFunctionOption(
        name="SPLIT_PART",
        signature="SPLIT_PART(value, delimiter, index)",
        template="SPLIT_PART(col_a, '-', 1)",
        description="Return one token from a split string.",
    ),
    UserDefinedAttributeFunctionOption(
        name="LPAD",
        signature="LPAD(value, length, pad)",
        template="LPAD(col_a, 8, '0')",
        description="Left-pad text to target length.",
    ),
    UserDefinedAttributeFunctionOption(
        name="RPAD",
        signature="RPAD(value, length, pad)",
        template="RPAD(col_a, 8, '0')",
        description="Right-pad text to target length.",
    ),
    UserDefinedAttributeFunctionOption(
        name="CAST",
        signature="CAST(value AS type)",
        template="CAST(col_a AS INTEGER)",
        description="Cast value to a target type.",
    ),
    UserDefinedAttributeFunctionOption(
        name="COALESCE",
        signature="COALESCE(value1, value2, ...)",
        template="COALESCE(col_a, 'unknown')",
        description="Return first non-null value.",
    ),
    UserDefinedAttributeFunctionOption(
        name="NULLIF",
        signature="NULLIF(value1, value2)",
        template="NULLIF(col_a, '')",
        description="Return null when values are equal.",
    ),
    # Bug-10638: the date-hierarchy generator writes its UDAs with EXTRACT,
    # CASE and FLOOR; a modeller can write the same expressions. One catalogue
    # validates generated and hand-written attributes alike.
    UserDefinedAttributeFunctionOption(
        name="EXTRACT",
        signature="EXTRACT(part FROM date)",
        template="EXTRACT(YEAR FROM col_a)",
        description="Return one part of a date or timestamp: YEAR, QUARTER, MONTH, WEEK, DAY, DOW, ISOYEAR.",
    ),
    UserDefinedAttributeFunctionOption(
        name="CASE",
        signature="CASE WHEN condition THEN value ELSE value END",
        template="CASE WHEN col_a > 0 THEN 'positive' ELSE 'other' END",
        description="Return a value chosen by conditions.",
    ),
    UserDefinedAttributeFunctionOption(
        name="FLOOR",
        signature="FLOOR(value)",
        template="FLOOR(col_a)",
        description="Round a number down to a whole number.",
    ),
]
FUNCTION_CATALOG.extend(
    UserDefinedAttributeFunctionOption(
        name=entry["name"].upper(),
        signature=entry["signature"],
        template=entry["template"],
        description=entry["description"],
    )
    for entry in MATHEMATICAL_FUNCTIONS
    if not entry["volatile"] and entry["name"].upper() not in {option.name for option in FUNCTION_CATALOG}
)
ALLOWED_FUNCTIONS = {fn.name for fn in FUNCTION_CATALOG}


def _template_renders(template: str, dialect: str) -> bool:
    """Whether the SQL generator that serves queries can write the offered form."""
    try:
        parse_scalar_expression(template).sql(dialect=dialect, unsupported_level=ErrorLevel.RAISE)
    except UnsupportedError:
        return False
    return True


def uda_function_catalog(dialect: str) -> list[UserDefinedAttributeFunctionOption]:
    """Offer deterministic functions supported by the table's source dialect."""
    available = []
    for option in FUNCTION_CATALOG:
        name = option.name.lower()
        entry = FUNCTIONS_BY_NAME.get(name)
        if entry is not None:
            if not any(has_postgres_math_translation(name, dialect, arity) for arity in entry["arities"]):
                continue
            if dialect == "postgres":
                # Connections do not record the server version. Advertise the
                # bundled PostgreSQL baseline and let validation check typed SQL.
                if entry.get("min_postgres_version", 0) > 15:
                    continue
                if "postgres_signature" in entry:
                    option = option.model_copy(update={"signature": entry["postgres_signature"]})
        elif not _template_renders(option.template, dialect):
            continue
        available.append(option)
    return available


FUNCTION_ALIASES = {
    "SUBSTR": "SUBSTRING",
    # sqlglot parses a CASE with one WHEN branch as its IF node.
    "IF": "CASE",
}
AGGREGATE_FUNCTIONS = {"SUM", "COUNT", "AVG", "MIN", "MAX", "COUNT_DISTINCT", "COUNTDISTINCT"}


@dataclass
class UdaValidationResult:
    parse_valid: bool
    columns_resolved: bool
    referenced_columns: list[str]
    referenced_column_ids: list[UUID]
    unsupported_functions: list[str]
    validation_error: str | None = None
    # Bug-10639: the expression with other UDAs of the table in place of their
    # names (physical columns only); equal to the input when it names none.
    expanded_expression: str | None = None
    canonical_expression: str | None = None
    referenced_column_types: dict[str, str] = field(default_factory=dict)
    depends_on_invalid_attribute: bool = False


def validate_uda_ast(
    expr_ast: exp.Expression,
    *,
    table: ModelTable,
    columns_by_name: dict[str, ModelColumn],
) -> UdaValidationResult:
    # Bug-10638: the function catalogue covers the generator's own output
    # (EXTRACT/CASE/FLOOR/CAST), so generated and hand-written attributes pass
    # the same rule; there is no generated-only bypass.
    # Disallow subqueries/SELECT-in-expression
    if expr_ast.find(exp.Subquery) is not None or expr_ast.find(exp.Select) is not None:
        raise ValueError("Subqueries are not allowed in user-defined attributes")

    if expr_ast.find(exp.Like, exp.ILike, exp.SimilarTo) is not None:
        raise ValueError("LIKE, ILIKE and SIMILAR TO are not supported in user-defined attributes")

    if expr_ast.find(exp.Parameter, exp.Placeholder) is not None:
        raise ValueError("Parameter placeholders are not allowed in user-defined attributes")

    # Disallow window functions
    if expr_ast.find(exp.Window) is not None:
        raise ValueError("Window functions are not allowed in user-defined attributes")

    # Disallow aggregate functions
    for node in expr_ast.find_all(exp.AggFunc):
        name = func_name(node) if isinstance(node, exp.Func) else getattr(node, "key", "AGG")
        if str(name).upper() in AGGREGATE_FUNCTIONS:
            raise ValueError("Aggregate functions (SUM, COUNT, AVG, MIN, MAX, ...) are not allowed in user-defined attributes")
        raise ValueError("Aggregate functions are not allowed in user-defined attributes")

    # Function allowlist enforcement
    unsupported = unsupported_functions(expr_ast, ALLOWED_FUNCTIONS, FUNCTION_ALIASES)
    if unsupported:
        raise ValueError(f"Unsupported function(s): {', '.join(unsupported)}")

    # Resolve column refs against same table
    allowed_quals = uda_table_qualifier_paths(table)
    referenced_columns: list[str] = []
    referenced_column_ids: list[UUID] = []
    referenced_column_types: dict[str, str] = {}

    physical = UdaPhysicalColumns(columns_by_name.values())
    for col in expr_ast.find_all(exp.Column):
        col_name = col.name
        if not col_name:
            continue

        qualifier_parts = tuple(
            str(part).strip('"').lower()
            for part in (col.catalog, col.db, col.table)
            if part
        )
        if qualifier_parts and qualifier_parts not in allowed_quals:
            qualifier = ".".join(qualifier_parts)
            raise ValueError(f"Cross-table reference is not allowed: {qualifier}.{col_name}")

        model_col = physical.resolve(col)
        if model_col is None:
            raise ValueError(f"Column '{col_name}' not found in table '{table.alias or table.physical_name}'")

        if model_col.id not in referenced_column_ids:
            referenced_columns.append(model_col.column_name)
            referenced_column_ids.append(model_col.id)
            if getattr(model_col, "data_type", None):
                referenced_column_types[model_col.column_name] = model_col.data_type

    return UdaValidationResult(
        parse_valid=True,
        columns_resolved=True,
        referenced_columns=referenced_columns,
        referenced_column_ids=referenced_column_ids,
        unsupported_functions=[],
        referenced_column_types=referenced_column_types,
    )


@dataclass
class ProposedAttribute:
    id: UUID | None
    table_id: UUID
    expression: str
    name: str | None = None


class UdaNameConflict(ValueError):
    """An authored name is already occupied in the table namespace."""


def check_uda_name(
    uda, *, table: ModelTable, siblings, columns_by_name: dict[str, ModelColumn],
) -> None:
    """Refuse a proposed name already used in the table's expression namespace."""
    if isinstance(uda, ProposedAttribute) and uda.name is not None and uda_name_conflicts(
        uda.name, table.id, siblings, columns_by_name.values(), exclude_id=uda.id,
    ):
        raise UdaNameConflict(
            f"A column or user-defined attribute named '{uda.name}' already exists "
            "for this table (ignoring letter case)"
        )


def validate_uda_expression(
    uda, *, table: ModelTable, siblings, columns_by_name: dict[str, ModelColumn],
) -> UdaValidationResult:
    """Expand and validate an attribute through the same rules in authoring and repair."""
    check_uda_name(uda, table=table, siblings=siblings, columns_by_name=columns_by_name)
    normalized = normalize_uda_expression_quoting(uda.expression)
    tree = parse_scalar_expression(normalized, nothing_else=True)
    physical = UdaPhysicalColumns(columns_by_name.values())
    changed = False
    for column in tree.find_all(exp.Column):
        model_column = physical.resolve(column)
        if model_column is not None and physical.canonicalize(column, model_column):
            changed = True
    canonical_expression = tree.sql(dialect="postgres") if changed else uda.expression
    referenced_attribute_ids: set[str] = set()
    try:
        expanded = expand_uda_expression(
            uda, siblings, columns_by_name.values(), expression=canonical_expression,
            owner_table=table, referenced_attribute_ids=referenced_attribute_ids,
        )
    except (ParseError, TokenError) as exc:
        raise ValueError(f"Expression parse error: {exc}") from exc
    result = validate_uda_ast(
        parse_scalar_expression(normalize_uda_expression_quoting(expanded), nothing_else=True),
        table=table, columns_by_name=columns_by_name,
    )
    result.canonical_expression = canonical_expression
    result.expanded_expression = expanded
    result.depends_on_invalid_attribute = any(
        str(sibling.id) in referenced_attribute_ids and sibling.validated is False
        for sibling in siblings
    )
    return result


def operand_types_match_source(
    validation: UdaValidationResult, discovery: Mapping[str, Mapping[str, Any]],
) -> bool:
    """Whether the source's current catalogue confirms every operand's saved type.

    The probe types its operands from model metadata. A native compiler can
    accept a changed column through implicit conversion, so the saved types
    must match the source's discovered types before a proof counts.
    """
    types = validation.referenced_column_types
    return len(types) == len(set(validation.referenced_column_ids)) and not any(
        data_type.strip().casefold() == "unknown"
        or str(discovery.get(name, {}).get("data_type", "")).casefold() != data_type.casefold()
        for name, data_type in types.items()
    )


_ARITHMETIC = (exp.Add, exp.Sub, exp.Mul, exp.Div, exp.Mod, exp.IntDiv)
_BITWISE = (exp.BitwiseAnd, exp.BitwiseOr, exp.BitwiseXor, exp.BitwiseLeftShift, exp.BitwiseRightShift)
_COMPARISONS = (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.NullSafeEQ, exp.NullSafeNEQ, exp.Nullif)
_FLOATING_TYPES = frozenset({exp.DataType.Type.FLOAT, exp.DataType.Type.DOUBLE, exp.DataType.Type.UDOUBLE})
_DATE_TYPES = frozenset({
    dtype for dtype in (exp.DataType.Type.DATE, getattr(exp.DataType.Type, "DATE32", None)) if dtype is not None
})
# PostgreSQL parameter and return kinds of the catalogue functions by position;
# the last kind repeats. "exact" admits integer and numeric (not floating-point);
# "integer" needs an integer type.
_NUMERIC_FUNCTIONS = frozenset(entry["name"].upper() for entry in MATHEMATICAL_FUNCTIONS)
_TEXT_RESULT_FUNCTIONS = frozenset({
    "CONCAT", "UPPER", "LOWER", "TRIM", "LTRIM", "RTRIM", "LEFT", "RIGHT",
    "SUBSTRING", "REPLACE", "SPLIT_PART", "LPAD", "RPAD",
})
_INTEGER_RESULT_FUNCTIONS = frozenset({"LENGTH", "WIDTH_BUCKET"})
_FLOAT_ONLY_FUNCTIONS = frozenset({
    "CBRT", "DEGREES", "ERF", "ERFC", "GAMMA", "PI", "RADIANS",
    "ACOS", "ACOSD", "ASIN", "ASIND", "ATAN", "ATAND", "ATAN2", "ATAN2D",
    "COS", "COSD", "COT", "COTD", "SIN", "SIND", "TAN", "TAND",
    "ACOSH", "ASINH", "ATANH", "COSH", "SINH", "TANH",
})
_FLOAT_PRESERVING_FUNCTIONS = frozenset({
    "ABS", "CEIL", "CEILING", "EXP", "FLOOR", "LN", "LOG", "POWER", "ROUND", "SIGN", "SQRT", "TRUNC",
})
_FUNCTION_PARAMETERS = {
    "UPPER": ("text",), "LOWER": ("text",), "LENGTH": ("text",),
    "TRIM": ("text",), "LTRIM": ("text",), "RTRIM": ("text",), "REPLACE": ("text",),
    "LEFT": ("text", "integer"), "RIGHT": ("text", "integer"), "SUBSTRING": ("text", "integer"),
    "SPLIT_PART": ("text", "text", "integer"),
    "LPAD": ("text", "integer", "text"), "RPAD": ("text", "integer", "text"),
    "FACTORIAL": ("integer",), "GCD": ("exact",), "LCM": ("exact",), "DIV": ("exact",), "MOD": ("exact",),
}
_TWO_ARGUMENT_PARAMETERS = {"ROUND": ("exact", "integer"), "TRUNC": ("exact", "integer"), "LOG": ("exact",)}
_KIND_NAMES = {
    "text": "a text operand", "number": "a numeric operand",
    "exact": "an integer or numeric (not floating-point) operand", "integer": "an integer operand",
}


def _canonical_func_name(node: exp.Func) -> str:
    name = func_name(node)
    return FUNCTION_ALIASES.get(name, name)


def _kind_family(kind: exp.DataType | None) -> str | None:
    if kind is None:
        return None
    if kind.this == exp.DataType.Type.BOOLEAN or (kind.this == exp.DataType.Type.BIT and not kind.expressions):
        return "boolean"
    if kind.this in exp.DataType.TEXT_TYPES:
        return "text"
    if kind.this in exp.DataType.NUMERIC_TYPES and kind.this != exp.DataType.Type.BIT:
        return "numeric"
    if kind.this in exp.DataType.TEMPORAL_TYPES:
        return "temporal"
    return None


def _is_date(node: exp.Expression | None) -> bool:
    if node is None:
        return False
    node = node.unnest()
    if isinstance(node, exp.Cast) and isinstance(node.to, exp.DataType):
        return node.to.this in _DATE_TYPES
    return node.type is not None and node.type.this in _DATE_TYPES


def _is_interval(node: exp.Expression | None) -> bool:
    if node is None:
        return False
    node = node.unnest()
    if isinstance(node, exp.Interval):
        return True
    return (
        isinstance(node, exp.Sub)
        and _type_family(node.this) == _type_family(node.expression) == "temporal"
        and not (_is_date(node.this) and _is_date(node.expression))
    )


def _type_family(node: exp.Expression | None) -> str | None:
    """Text, numeric, temporal or boolean; None when PostgreSQL would resolve the type from context."""
    if node is None:
        return None
    node = node.unnest()
    # A quoted literal or NULL is PostgreSQL's untyped 'unknown' and takes the other operand's type.
    if (
        isinstance(node, (exp.Null, exp.Placeholder))
        or (isinstance(node, exp.Literal) and node.is_string)
        or (isinstance(node, exp.ByteString) and not node.args.get("is_bytes"))
    ):
        return None
    if isinstance(node, exp.Literal) and node.is_number:
        return "numeric"
    if isinstance(node, exp.Boolean):
        return "boolean"
    if isinstance(node, exp.Cast):
        return _kind_family(node.to) if isinstance(node.to, exp.DataType) else None
    if isinstance(node, exp.Sub):
        left_family, right_family = _type_family(node.this), _type_family(node.expression)
        if left_family == right_family == "temporal":
            # SQLGlot keeps the date type; PostgreSQL returns an integer for dates
            # and an interval for timestamps.
            return "numeric" if _is_date(node.this) and _is_date(node.expression) else None
        if left_family == "temporal":
            return "temporal"
        return _kind_family(node.type) or ("numeric" if "numeric" in (left_family, right_family) else None)
    if isinstance(node, exp.Add):
        left_family, right_family = _type_family(node.this), _type_family(node.expression)
        if "temporal" in (left_family, right_family):
            return "temporal"
        return _kind_family(node.type) or ("numeric" if "numeric" in (left_family, right_family) else None)
    if isinstance(node, (exp.Mul, exp.Div)):
        return None if _is_interval(node.this) or _is_interval(node.expression) else "numeric"
    if isinstance(node, (exp.Mod, exp.IntDiv, exp.Neg, exp.BitwiseNot, *_BITWISE, exp.Extract)):
        return "numeric"
    if isinstance(node, exp.DPipe):
        return None if any(
            op is not None and isinstance(op.unnest(), exp.Array) for op in (node.this, node.expression)
        ) else "text"
    if isinstance(node, (exp.And, exp.Or, exp.Not, exp.Is, exp.In, exp.Between)):
        return "boolean"
    if isinstance(node, _COMPARISONS):
        return _type_family(node.this) if isinstance(node, exp.Nullif) else "boolean"
    if isinstance(node, exp.Coalesce):
        return _kind_family(node.type) or next(
            (family for family in map(_type_family, (node.this, *node.expressions)) if family), None,
        )
    if isinstance(node, exp.Case):
        results = [branch.args.get("true") for branch in node.args.get("ifs") or ()]
        results.append(node.args.get("default"))
        return _kind_family(node.type) or next((family for family in map(_type_family, results) if family), None)
    if isinstance(node, exp.If):
        return _kind_family(node.type) or next(
            (family for family in map(_type_family, (node.args.get("true"), node.args.get("false"))) if family),
            None,
        )
    if isinstance(node, exp.Func):
        name = _canonical_func_name(node)
        if name in _TEXT_RESULT_FUNCTIONS:
            return "text"
        if name in _NUMERIC_FUNCTIONS or name in _INTEGER_RESULT_FUNCTIONS:
            return "numeric"
    return _kind_family(node.type)


def infer_uda_output_type(
    tree: exp.Expression, column_types: Mapping[str, str],
) -> str | None:
    """Infer a supported declaration from a statically bound scalar expression.

    A type hint describes an operand family. The actual source types and output
    must still be proved through the ordinary validation path.
    """
    typed = tree.copy()
    for column in typed.find_all(exp.Column):
        if data_type := column_types.get(column.name.lower()):
            column.type = parse_scalar_type(data_type)
    if mismatch := _canonical_type_mismatch(typed):
        raise ValueError(mismatch)
    scalar = typed.unnest()
    # A searched CASE without ELSE retains the THEN expression's scalar type.
    if isinstance(scalar, exp.Case) and len(scalar.args["ifs"]) == 1 and scalar.args.get("default") is None:
        scalar = scalar.args["ifs"][0].args["true"].unnest()
    if _is_date(scalar):
        return "date"
    family = _type_family(scalar)
    if family == "numeric":
        return "numeric"
    if family == "text" or isinstance(scalar, exp.Literal) and scalar.is_string:
        return "varchar"
    return None


def _is_integer(node: exp.Expression | None) -> bool:
    if node is None:
        return False
    node = node.unnest()
    if isinstance(node, exp.Literal):
        return node.is_int
    if isinstance(node, (exp.Neg, exp.BitwiseNot)):
        return _is_integer(node.this)
    if isinstance(node, exp.Cast) and isinstance(node.to, exp.DataType):
        return node.to.this in exp.DataType.INTEGER_TYPES
    if isinstance(node, exp.Sub) and _is_date(node.this) and _is_date(node.expression):
        return True
    if isinstance(node, _BITWISE):
        return True
    if isinstance(node, exp.Nullif):
        return _is_integer(node.this)
    if isinstance(node, (exp.Add, exp.Sub, exp.Mul, exp.Div, exp.Mod)):
        operands = (node.this, node.expression)
        return all(_type_family(op) is None or _is_integer(op) for op in operands) and any(
            _is_integer(op) for op in operands
        )
    if isinstance(node, exp.Case):
        results = [branch.args.get("true") for branch in node.args.get("ifs") or ()]
        if node.args.get("default") is not None:
            results.append(node.args["default"])
        return all(_type_family(result) is None or _is_integer(result) for result in results)
    if isinstance(node, exp.If):
        results = [result for result in (node.args.get("true"), node.args.get("false")) if result is not None]
        return all(_type_family(result) is None or _is_integer(result) for result in results)
    if isinstance(node, exp.Coalesce):
        return all(_type_family(arg) is None or _is_integer(arg) for arg in (node.this, *node.expressions))
    if isinstance(node, exp.Func):
        name = _canonical_func_name(node)
        if name in _INTEGER_RESULT_FUNCTIONS:
            return True
        if name in {"ABS", "GCD", "LCM"}:
            return all(_type_family(arg) is None or _is_integer(arg) for arg in node.iter_expressions())
        return False
    return node.type is not None and node.type.this in exp.DataType.INTEGER_TYPES


def _is_floating(node: exp.Expression | None) -> bool:
    """Whether PostgreSQL types this numeric expression as floating point.

    SQLGlot annotates exact decimal literals such as ``1.25`` as DOUBLE, so
    floating-point provenance is tracked from columns, casts and float-only
    PostgreSQL functions rather than from literal annotations.
    """
    if node is None:
        return False
    node = node.unnest()
    if isinstance(node, exp.Column):
        return node.type is not None and node.type.this in _FLOATING_TYPES
    if isinstance(node, exp.Cast) and isinstance(node.to, exp.DataType):
        return node.to.this in _FLOATING_TYPES
    if isinstance(node, exp.Neg):
        return _is_floating(node.this)
    if isinstance(node, (exp.Add, exp.Sub, exp.Mul, exp.Div)):
        return _is_floating(node.this) or _is_floating(node.expression)
    if isinstance(node, exp.Case):
        results = [branch.args.get("true") for branch in node.args.get("ifs") or ()]
        results.append(node.args.get("default"))
        return any(_is_floating(result) for result in results)
    if isinstance(node, exp.If):
        return _is_floating(node.args.get("true")) or _is_floating(node.args.get("false"))
    if isinstance(node, exp.Coalesce):
        return any(_is_floating(arg) for arg in (node.this, *node.expressions))
    if isinstance(node, exp.Nullif):
        return _is_floating(node.this)
    if isinstance(node, exp.Func):
        name = _canonical_func_name(node)
        if name in _FLOAT_ONLY_FUNCTIONS:
            return True
        if name in _FLOAT_PRESERVING_FUNCTIONS:
            return any(_is_floating(arg) for arg in node.iter_expressions())
    return False


def _accepts(kind: str, node: exp.Expression | None) -> bool:
    """Whether a PostgreSQL parameter of this kind accepts the typed operand without a cast."""
    family = _type_family(node)
    if family is None:
        return True
    if kind == "text":
        return family == "text"
    if family != "numeric":
        return False
    if kind == "integer":
        return _is_integer(node)
    return kind != "exact" or not _is_floating(node)


def _families_conflict(*operands) -> bool:
    return len({family for family in map(_type_family, operands) if family}) > 1


def _arithmetic_accepts(node: exp.Expression) -> bool:
    left, right = node.this, node.expression
    if isinstance(node, (exp.Mod, exp.IntDiv)):
        return _accepts("exact", left) and _accepts("exact", right)
    families = (_type_family(left), _type_family(right))
    if "temporal" not in families:
        return _accepts("number", left) and _accepts("number", right)
    if not isinstance(node, (exp.Add, exp.Sub)):
        return False
    if None in families:
        return True  # An interval or untyped literal resolves from the other operand.
    if isinstance(node, exp.Sub) and families == ("temporal", "temporal"):
        return True
    # date + integer, integer + date and date - integer.
    date, number = (left, right) if families[0] == "temporal" else (right, left)
    return (
        (isinstance(node, exp.Add) or families[0] == "temporal")
        and _is_date(date) and _accepts("integer", number)
    )


def _width_bucket_mismatch(node: exp.Func) -> str | None:
    arguments = list(node.iter_expressions())
    if len(arguments) == 4:
        for index, (argument, kind) in enumerate(zip(arguments, ("number", "number", "number", "integer"))):
            if not _accepts(kind, argument):
                return f"WIDTH_BUCKET needs {_KIND_NAMES[kind]} as argument {index + 1}: {node.sql(dialect='postgres')}"
        return None
    if len(arguments) != 2:
        return None
    operand, thresholds = arguments[0], arguments[1].unnest()
    if isinstance(thresholds, exp.Array):
        if _families_conflict(operand, *thresholds.expressions):
            return f"No PostgreSQL operator compares these operand types: {node.sql(dialect='postgres')}"
        return None
    if isinstance(thresholds, exp.Cast) and isinstance(thresholds.to, exp.DataType):
        if thresholds.to.this == exp.DataType.Type.ARRAY:
            element_type = thresholds.to.expressions[0] if thresholds.to.expressions else None
            element_family = _kind_family(element_type) if isinstance(element_type, exp.DataType) else None
            operand_family = _type_family(operand)
            if element_family and operand_family and element_family != operand_family:
                return f"No PostgreSQL operator compares these operand types: {node.sql(dialect='postgres')}"
            return None
    if _type_family(thresholds) is not None:
        return f"WIDTH_BUCKET needs an array of thresholds as argument 2: {node.sql(dialect='postgres')}"
    return None


def _parameter_mismatch(name: str, node: exp.Func) -> str | None:
    if name == "WIDTH_BUCKET":
        return _width_bucket_mismatch(node)
    arguments = list(node.iter_expressions())
    kinds = (_TWO_ARGUMENT_PARAMETERS.get(name) if len(arguments) == 2 else None) or _FUNCTION_PARAMETERS.get(name)
    if kinds is None and name in _NUMERIC_FUNCTIONS:
        kinds = ("number",)
    for index, argument in enumerate(arguments if kinds else ()):
        kind = kinds[min(index, len(kinds) - 1)]
        if not _accepts(kind, argument):
            return f"{name} needs {_KIND_NAMES[kind]} as argument {index + 1}: {node.sql(dialect='postgres')}"
    return None


def _condition_mismatch(condition: exp.Expression | None) -> str | None:
    if _type_family(condition) in {"text", "numeric", "temporal"}:
        return f"A condition must be Boolean: {condition.sql(dialect='postgres')}"
    return None


def _case_mismatch(node: exp.Case) -> str | None:
    selector = node.this
    for branch in node.args.get("ifs") or []:
        value = branch.this
        if selector is None:
            mismatch = _condition_mismatch(value)
            if mismatch:
                return mismatch
        elif _families_conflict(selector, value):
            # A simple CASE compares its selector with each WHEN value by equality.
            return (
                "No PostgreSQL operator compares these operand types: "
                f"{exp.EQ(this=selector.copy(), expression=value.copy()).sql(dialect='postgres')}"
            )
    results = [branch.args.get("true") for branch in node.args.get("ifs") or []]
    if _families_conflict(*results, node.args.get("default")):
        return f"PostgreSQL cannot match the result types of: {node.sql(dialect='postgres')}"
    return None


def _node_mismatch(node: exp.Expression) -> str | None:
    if isinstance(node, _ARITHMETIC):
        if not _arithmetic_accepts(node):
            return f"No PostgreSQL operator accepts these operand types: {node.sql(dialect='postgres')}"
    elif isinstance(node, _BITWISE):
        if not (_accepts("integer", node.this) and _accepts("integer", node.expression)):
            return f"No PostgreSQL operator accepts these operand types: {node.sql(dialect='postgres')}"
    elif isinstance(node, exp.BitwiseNot):
        if not _accepts("integer", node.this):
            return f"No PostgreSQL operator accepts these operand types: {node.sql(dialect='postgres')}"
    elif isinstance(node, exp.Neg):
        if not _accepts("number", node.this):
            return f"No PostgreSQL operator accepts these operand types: {node.sql(dialect='postgres')}"
    elif isinstance(node, exp.DPipe):
        families = {_type_family(node.this), _type_family(node.expression)}
        if None not in families and "text" not in families:
            return f"|| needs a text operand: {node.sql(dialect='postgres')}"
    elif isinstance(node, (exp.And, exp.Or)):
        return _condition_mismatch(node.this) or _condition_mismatch(node.expression)
    elif isinstance(node, exp.Not):
        return _condition_mismatch(node.this)
    elif isinstance(node, exp.Is) and node.expression is not None and isinstance(node.expression.unnest(), exp.Boolean):
        return _condition_mismatch(node.this)
    elif isinstance(node, _COMPARISONS):
        right = node.expression.unnest() if node.expression is not None else None
        if not isinstance(node, exp.Nullif) and isinstance(right, (exp.Any, exp.All)):
            target = right.this.unnest() if right.this is not None else None
            if isinstance(target, exp.Array) and any(
                _families_conflict(node.this, element) for element in target.expressions
            ):
                return f"No PostgreSQL operator compares these operand types: {node.sql(dialect='postgres')}"
        elif _families_conflict(node.this, node.expression):
            return f"No PostgreSQL operator compares these operand types: {node.sql(dialect='postgres')}"
    elif isinstance(node, (exp.In, exp.Between)):
        # PostgreSQL compares the operand with each list value or bound in turn.
        others = node.expressions if isinstance(node, exp.In) else (node.args.get("low"), node.args.get("high"))
        if any(_families_conflict(node.this, other) for other in others):
            return f"No PostgreSQL operator compares these operand types: {node.sql(dialect='postgres')}"
    elif isinstance(node, exp.Case):
        return _case_mismatch(node)
    elif isinstance(node, exp.If):
        if not isinstance(node.parent, exp.Case):
            if _families_conflict(node.args.get("true"), node.args.get("false")):
                return f"PostgreSQL cannot match the result types of: {node.sql(dialect='postgres')}"
            return _condition_mismatch(node.this)
    elif isinstance(node, exp.Coalesce):
        if _families_conflict(node.this, *node.expressions):
            return f"PostgreSQL cannot match the result types of: {node.sql(dialect='postgres')}"
    elif isinstance(node, exp.Array):
        if _families_conflict(*node.expressions):
            return f"PostgreSQL cannot match the element types of: {node.sql(dialect='postgres')}"
    elif isinstance(node, exp.Cast):
        families = {_type_family(node.this), _kind_family(node.to) if isinstance(node.to, exp.DataType) else None}
        if families in ({"temporal", "numeric"}, {"temporal", "boolean"}):
            return f"PostgreSQL has no cast between these types: {node.sql(dialect='postgres')}"
    elif isinstance(node, exp.Extract):
        if _type_family(node.expression) in {"text", "numeric", "boolean"}:
            return f"EXTRACT needs a date or timestamp operand: {node.sql(dialect='postgres')}"
    elif isinstance(node, exp.Func):
        return _parameter_mismatch(_canonical_func_name(node), node)
    return None


def _canonical_type_mismatch(tree: exp.Expression) -> str | None:
    """Why PostgreSQL has no operator, function or cast for the typed expression, or None.

    The tree must carry source types (``annotate_source_types``). A native
    compiler can convert text, numbers, dates and Booleans implicitly;
    PostgreSQL resolves only untyped literals from context, so every operator,
    comparison (including the implicit equality of a simple CASE), condition
    and function parameter is checked against its PostgreSQL signature.
    """
    for node in tree.walk():
        mismatch = _node_mismatch(node)
        if mismatch:
            return mismatch
    return None


async def probe_uda_expression(
    db, *, physical_name: str, connection: ProjectConnection,
    expression: str, referenced_column_types: dict[str, str], tenant_slug: str | None,
    sample: bool, expected_output_type: str | None = None,
) -> UserDefinedAttributeLiveValidationResult:
    """Ask the source to validate a scalar expression, optionally reading one sample."""
    from sqlglot.schema import MappingSchema

    from shared.connector_qualify import CONNECTOR_TO_SQLGLOT_DIALECT, registered_relation
    from shared.schemas.connection_type import normalize_connection_type
    from shared.source_executor import execute_source_sql
    from shared.source_pool import session_tenant_id
    from shared.sqlglot_postgres_functions import annotate_source_types, rewrite_postgres_functions

    connector = normalize_connection_type(connection.connection_type.lower())
    dialect = CONNECTOR_TO_SQLGLOT_DIALECT.get(connector, "postgres")
    try:
        # Consume only one validated scalar AST and use the registered relation.
        scalar = parse_scalar_expression(expression, nothing_else=True)
        for column in scalar.find_all(exp.Column):
            # Static validation has already resolved any qualifier to this table.
            for qualifier in ("catalog", "db", "table"):
                column.set(qualifier, None)
        relation = registered_relation(physical_name)
        tree = exp.select(exp.alias_(exp.Paren(this=scalar), "__uda_probe")).from_(relation).limit(int(sample))
        schema = MappingSchema(normalize=False)
        if referenced_column_types:
            schema_types = {
                name: parse_scalar_type(data_type) or data_type
                for name, data_type in referenced_column_types.items()
            }
            schema.add_table(relation, schema_types, dialect="postgres")
        if dialect != "postgres":
            # A native compiler can accept implicit conversions that the
            # canonical PostgreSQL expression has no operator or function for.
            # Type a copy so the rendered probe matches the serving renderer's.
            typed = tree.copy()
            annotate_source_types(typed, schema, mark_physical_columns=True)
            mismatch = _canonical_type_mismatch(typed)
            if mismatch:
                raise ValueError(mismatch)
        probe_sql = rewrite_postgres_functions(tree, dialect, schema=schema).sql(dialect=dialect)
    except Exception as exc:
        return UserDefinedAttributeLiveValidationResult(
            executed=False, success=False,
            error=f"Could not translate probe to source dialect: {exc}", sample_value=None,
        )

    result_types: dict[str, str] = {}
    try:
        # The scoped ProjectConnection carries the external endpoint. Keep the
        # restoration transaction and its locks outside the source executor.
        rows, _ = await execute_source_sql(
            connection, probe_sql, tenant_session=db if sample else None,
            purpose="uda_validation_probe", tenant_slug=tenant_slug or session_tenant_id(db),
            read_only=True, max_rows=int(sample),
            **({"column_types": result_types} if expected_output_type is not None else {}),
        )
    except Exception as exc:
        return UserDefinedAttributeLiveValidationResult(
            executed=True, success=False,
            error=f"{type(exc).__name__}: {exc}", sample_value=None,
        )
    if expected_output_type is not None:
        actual = next((kind for name, kind in result_types.items() if name.casefold() == "__uda_probe"), None)
        if not _compatible_output_type(actual, expected_output_type, dialect, probe_sql):
            return UserDefinedAttributeLiveValidationResult(
                executed=True, success=False, sample_value=None,
                error=f"Source result type '{actual or 'unknown'}' does not match '{expected_output_type}'.",
            )
    value = rows[0].get("__uda_probe") if sample and rows else None
    return UserDefinedAttributeLiveValidationResult(
        executed=True, success=True, error=None, sample_value=None if value is None else str(value),
    )


def _is_whole_number_result(expression: exp.Expression | None, dialect: str) -> bool:
    if expression is None:
        return True  # CASE without ELSE returns NULL when no branch matches.
    expression = expression.unnest()
    if isinstance(expression, exp.Null):
        return True
    if isinstance(expression, exp.Cast) and isinstance(expression.to, exp.DataType):
        if isinstance(expression.this.unnest(), exp.Null):
            return True
        shape = numeric_column_shape(expression.to.sql(dialect=dialect), dialect)
        return shape is not None and (
            shape.kind == "integer" or (shape.kind == "exact" and shape.scale is not None and shape.scale <= 0)
        )
    if isinstance(expression, exp.Case):
        return all(
            _is_whole_number_result(branch.args["true"], dialect) for branch in expression.args["ifs"]
        ) and _is_whole_number_result(expression.args.get("default"), dialect)
    if isinstance(expression, exp.Coalesce):
        return all(
            _is_whole_number_result(operand, dialect)
            for operand in (expression.this, *expression.expressions)
        )
    if isinstance(expression, exp.Neg):
        expression = expression.this.unnest()
    if isinstance(expression, exp.Literal) and expression.is_number:
        try:
            value = Decimal(expression.this)
        except InvalidOperation:
            return False
        return value.is_finite() and value == value.to_integral_value()
    return False


def _projection_is_whole_number(probe_sql: str, dialect: str) -> bool:
    # Translation can change cast semantics. Check the projection that the source accepted.
    try:
        statement = parse_single_statement(probe_sql, read=dialect)
    except (ParseError, TokenError, ValueError):
        return False
    if not isinstance(statement, exp.Select) or len(statement.expressions) != 1:
        return False
    projection = statement.expressions[0]
    return isinstance(projection, exp.Alias) and _is_whole_number_result(projection.this, dialect)


def _compatible_output_type(actual: str | None, expected: str, dialect: str, probe_sql: str) -> bool:
    if not actual or not expected.strip():
        return False
    declared = parse_scalar_type(expected)
    try:
        result = exp.DataType.build(actual, dialect=dialect)
    except (ParseError, TokenError, ValueError):
        return False
    if declared is None:
        return False
    if declared.this in exp.DataType.NUMERIC_TYPES:
        shape = numeric_column_shape(actual, dialect)
        if shape is None:
            return False
        if declared.this not in exp.DataType.INTEGER_TYPES or shape.kind == "integer":
            return True
        if shape.kind != "exact":
            return False
        if shape.scale is not None:
            return shape.scale <= 0
        return _projection_is_whole_number(probe_sql, dialect)
    if declared.this in exp.DataType.TEXT_TYPES:
        return result.this in exp.DataType.TEXT_TYPES
    # Imported definitions can also have a temporal or Boolean declaration.
    return (
        declared.this in exp.DataType.TEMPORAL_TYPES or declared.this == exp.DataType.Type.BOOLEAN
    ) and result.this == declared.this
