"""Which functions in a statement are outside standard SQL.

A function the SQL parser does not recognise (``exp.Anonymous``) is a
source-specific function: it can run SQL text (``query_to_xml``, ``dblink``),
read files, change the session (``set_config``) or wait (``pg_sleep``). None of
that is bound by the model, so with the ``query.standard_sql_functions_only``
setting on, a statement that calls one is refused at binding for every caller.
The mathematical vocabulary, the clock functions of
``shared/sqlglot_time_of_query.py`` and a short approved list (``.json`` beside this
file) are standard even where the parser does not recognise them. Readers of
files, raw commands and source identity functions are refused although the
parser recognises them.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
import json
from pathlib import Path
import re

from sqlglot import Dialect, exp
from sqlglot.tokens import TokenType

from shared.semantic.mathematical_functions import (
    mathematical_function_name,
    mathematical_function_names,
)
from shared.sqlglot_time_of_query import (
    TIME_OF_QUERY_FUNCTIONS,
    common_type_operands,
    values_columns,
)

SETTING_KEY = "query.standard_sql_functions_only"

_APPROVED = frozenset(
    json.loads(Path(__file__).with_suffix(".json").read_text(encoding="utf-8"))[
        "approved_unrecognised"
    ]
) | mathematical_function_names() | TIME_OF_QUERY_FUNCTIONS
_SOURCE_IDENTITY_FUNCTIONS = (
    exp.CurrentAccount, exp.CurrentAccountName, exp.CurrentAvailableRoles,
    exp.CurrentCatalog, exp.CurrentClient, exp.CurrentDatabase, exp.CurrentIpAddress,
    exp.CurrentOrganizationName, exp.CurrentOrganizationUser, exp.CurrentRegion,
    exp.CurrentRole, exp.CurrentRoleType, exp.CurrentSchema, exp.CurrentSchemas,
    exp.CurrentSecondaryRoles, exp.CurrentSession, exp.CurrentStatement,
    exp.CurrentTransaction, exp.CurrentUser, exp.CurrentUserId, exp.CurrentVersion,
    exp.CurrentWarehouse, exp.SessionUser,
)
_REFUSED_RECOGNISED = (exp.ReadCSV, exp.ReadParquet, exp.Command)

# SQLGlot also uses Func for grammar constructs. These forms do not look up
# a routine by name and argument types. Their children still need checking,
# including the time-of-query checks for coercions and casts.
_GROUPING_NODE = getattr(exp, "Grouping", None)
_FUNCTION_SYNTAX = frozenset(
    node for node in (
        exp.And, exp.Array, exp.Case, exp.Cast, exp.Coalesce, exp.Exists,
        exp.Greatest, exp.Least, exp.Nullif, exp.Or, exp.TryCast, _GROUPING_NODE,
    )
    if node is not None
)
_SYNTAX_SPELLINGS = frozenset({
    "AND", "ARRAY", "CASE", "CAST", "COALESCE", "EXISTS",
    "GREATEST", "GROUPING", "LEAST", "NULLIF", "OR", "TRY_CAST",
})
_RENDERED_FUNC_RE = re.compile(r'^(?:"([^"]+)"|([A-Za-z_][A-Za-z0-9_$]*))\s*\(')


@dataclass(frozen=True)
class SourceColumnArgument:
    """An expression operand whose type comes from a physical PostgreSQL column."""

    relation: str
    name: str


@dataclass(frozen=True)
class RoutineCall:
    """One SQL routine invocation and its bound PostgreSQL argument types."""

    schema: str | None
    name: str
    arg_types: tuple[str | SourceColumnArgument | None, ...]
    is_aggregate: bool = False


@dataclass(frozen=True)
class SourceCast:
    """One conversion in rendered PostgreSQL SQL."""

    source_type: str | SourceColumnArgument | None
    target_type: str | SourceColumnArgument | None
    literal: str | None = None
    implicit: bool = False


@dataclass(frozen=True)
class SourceOperator:
    """An operator in rendered PostgreSQL SQL and its operands before coercion."""

    name: str
    arg_types: tuple[str | SourceColumnArgument | None, ...]
    literals: tuple[str | None, ...]


_PG_OPERATORS = {
    exp.Add: "+",
    exp.Sub: "-",
    exp.Mul: "*",
    exp.Div: "/",
    exp.Mod: "%",
    exp.Pow: "^",
    exp.Neg: "-",
    exp.BitwiseNot: "~",
    exp.BitwiseAnd: "&",
    exp.BitwiseOr: "|",
    exp.BitwiseXor: "#",
    exp.BitwiseLeftShift: "<<",
    exp.BitwiseRightShift: ">>",
    exp.EQ: "=",
    exp.NEQ: "<>",
    exp.LT: "<",
    exp.LTE: "<=",
    exp.GT: ">",
    exp.GTE: ">=",
    exp.NullSafeEQ: "=",
    exp.NullSafeNEQ: "=",
    exp.Nullif: "=",
    exp.DPipe: "||",
    exp.Like: "~~",
    exp.ILike: "~~*",
}
_NON_OPERATOR_SYNTAX = (exp.And, exp.Or, exp.Dot, exp.Is, exp.Collate, exp.Not, exp.Paren)
_BOOLEAN_EXPRESSIONS = (
    exp.And, exp.Or, exp.Not, exp.Is, exp.Exists, exp.EQ, exp.NEQ, exp.LT, exp.LTE,
    exp.GT, exp.GTE, exp.NullSafeEQ, exp.NullSafeNEQ, exp.Like, exp.ILike,
)
_COMMON_RESULT_EXPRESSIONS = (exp.Case, exp.Coalesce, exp.Greatest, exp.Least)


def _pg_identifier(node: exp.Expression) -> str | None:
    if not isinstance(node, exp.Identifier):
        return None
    return node.name if node.quoted else node.name.lower()


def _explicit_schema(node: exp.Expression) -> tuple[str | None, bool]:
    if isinstance(node.parent, exp.Dot) and node.arg_key == "expression":
        schema = _pg_identifier(node.parent.this)
        return (schema, schema is not None)
    return None, True


def _pg_int_literal_type(value: int) -> str:
    if -(2**31) <= value < 2**31:
        return "integer"
    if -(2**63) <= value < 2**63:
        return "bigint"
    return "numeric"


def _pg_cast_target(cast: exp.Cast) -> str | None:
    target = cast.to
    if isinstance(target, exp.DataType) and target.this != exp.DType.UNKNOWN:
        return target.sql(dialect="postgres")
    return None


def _pg_arg_type(
    arg: exp.Expression | None,
    column_argument: Callable[[exp.Column], str | SourceColumnArgument | None] | None,
) -> str | SourceColumnArgument | None:
    if arg is None:
        return None
    arg = arg.unnest()
    if isinstance(arg, exp.Null):
        return None
    if isinstance(arg, exp.Boolean):
        return "boolean"
    if isinstance(arg, exp.Interval):
        return "interval"
    if isinstance(arg, exp.Neg) and arg.this is not None:
        inner = arg.this.unnest()
        if isinstance(inner, exp.Literal) and inner.is_number:
            if inner.is_int:
                try:
                    return _pg_int_literal_type(-int(inner.this))
                except ValueError:
                    return "numeric"
            return "numeric"
        return None
    if isinstance(arg, exp.Literal):
        if arg.is_string:
            return "unknown"
        if arg.is_int:
            try:
                return _pg_int_literal_type(int(arg.this))
            except ValueError:
                return "numeric"
        if arg.is_number:
            return "numeric"
        return None
    if isinstance(arg, exp.Cast):
        return _pg_cast_target(arg)
    if isinstance(arg, exp.Column) and column_argument is not None:
        return column_argument(arg)
    return None


def _same_known_type(
    input_types: Iterable[str | SourceColumnArgument | None],
) -> str | SourceColumnArgument | None:
    types = set(input_types) - {"unknown"}
    if len(types) == 1:
        return types.pop()
    return None if types else "pg_catalog.text"


def common_source_type(
    operands: Iterable[exp.Expression],
    column_argument: Callable[[exp.Column], str | SourceColumnArgument | None] | None = None,
) -> str | SourceColumnArgument | None:
    """Identify the result type without guessing a promotion between typed inputs."""
    return _same_known_type(
        "unknown" if isinstance(value, exp.Null) else _pg_cast_source(value, column_argument)
        for value in (operand.unnest() for operand in operands)
    )


def _pg_cast_source(
    operand: exp.Expression,
    column_argument: Callable[[exp.Column], str | SourceColumnArgument | None] | None,
) -> str | SourceColumnArgument | None:
    if isinstance(operand, _COMMON_RESULT_EXPRESSIONS):
        return common_source_type(
            (arg for arg in common_type_operands(operand) if arg is not None), column_argument,
        )
    if isinstance(operand, exp.Nullif):
        left = _pg_cast_source(operand.this.unnest(), column_argument)
        right = operand.expression.unnest()
        if left in ("TEXT", "pg_catalog.text") and (
            isinstance(right, exp.Null) or _pg_cast_source(right, column_argument) in ("unknown", left)
        ):
            # The separately checked equality operator has an exact text
            # signature. NULLIF returns its first argument after coercion.
            return left
    if isinstance(operand, exp.Trim) and isinstance(operand.this, exp.Cast):
        # The catalogue separately proves the btrim/ltrim/rtrim call and
        # rejects other viable overloads that could change this result type.
        if _pg_cast_target(operand.this) == "TEXT":
            return "text"
    return _pg_arg_type(operand, column_argument)


def _boolean_operands(tree: exp.Expression) -> Iterable[exp.Expression]:
    """Yield expressions that PostgreSQL coerces to Boolean through syntax."""
    for node in tree.find_all(exp.And, exp.Or, exp.Not, exp.Is, exp.Case, exp.Where, exp.Having, exp.Join):
        if isinstance(node, (exp.And, exp.Or)):
            yield node.this
            yield node.expression
        elif isinstance(node, exp.Is):
            if isinstance(node.expression, exp.Boolean):
                yield node.this
        elif isinstance(node, exp.Case):
            if node.this is None:
                yield from (branch.this for branch in node.args["ifs"])
        elif isinstance(node, exp.Join):
            if (predicate := node.args.get("on")) is not None:
                yield predicate
        else:
            # A PostgreSQL aggregate FILTER also wraps its predicate in WHERE.
            yield node.this


def _common_result_casts(
    tree: exp.Expression,
    column_argument: Callable[[exp.Column], str | SourceColumnArgument | None] | None,
) -> list[SourceCast]:
    """Prove each common type before accepting its implicit conversions."""
    casts: list[SourceCast] = []
    outputs: dict[int, tuple[str | SourceColumnArgument | None, ...]] = {}

    def common_type(
        operands: Iterable[exp.Expression | str | SourceColumnArgument | None],
    ) -> str | SourceColumnArgument | None:
        input_types = []
        literals = []
        for operand in operands:
            if not isinstance(operand, exp.Expression):
                input_types.append(operand)
                continue
            value = operand.unnest()
            if isinstance(value, exp.Null) or (isinstance(value, exp.Literal) and value.is_string):
                input_types.append("unknown")
                literals.append(value.this if isinstance(value, exp.Literal) else None)
            else:
                input_types.append(_pg_cast_source(value, column_argument))
        target = _same_known_type(input_types)
        if target is None:
            casts.append(SourceCast(None, None))
        elif target != "pg_catalog.text":
            casts.extend(SourceCast("unknown", target, literal, implicit=True) for literal in literals)
        return target

    def projections(query: exp.Expression) -> tuple[exp.Expression | str | SourceColumnArgument | None, ...]:
        query = query.unnest()
        if isinstance(query, exp.Select) and not query.is_star:
            return tuple(projection.unalias() for projection in query.expressions)
        return outputs.get(id(query), ())

    # A set operation resolves its child pairs first. VALUES resolves each
    # entire column at once, including when it is a child of a set operation.
    nodes = tree.find_all(*_COMMON_RESULT_EXPRESSIONS, exp.Array, exp.Values, exp.SetOperation, bfs=False)
    for node in reversed(list(nodes)):
        if isinstance(node, exp.SetOperation):
            left, right = projections(node.left), projections(node.right)
            if not left or len(left) != len(right) or node.args.get("by_name"):
                casts.append(SourceCast(None, None))
                continue
            outputs[id(node)] = tuple(common_type(pair) for pair in zip(left, right))
        elif isinstance(node, exp.Values):
            rows = node.expressions
            if not rows or len({len(row.expressions) for row in rows}) != 1:
                casts.append(SourceCast(None, None))
                continue
            outputs[id(node)] = tuple(common_type(column) for column in values_columns(node))
        elif isinstance(node, exp.Array):
            if node.expressions:
                common_type(node.expressions)
        else:
            # CASE without ELSE still supplies an untyped NULL default.
            common_type(arg if arg is not None else exp.Null() for arg in common_type_operands(node))
    return casts


def extract_source_casts(
    tree: exp.Expression,
    *,
    column_argument: Callable[[exp.Column], str | SourceColumnArgument | None] | None = None,
) -> tuple[SourceCast, ...]:
    """Collect explicit casts and implicit casts required by PostgreSQL syntax.

    A missing type records an unproven conversion. The source catalogue
    checks the conversion before any target type can prove a routine call.
    """
    casts = []
    for cast in tree.find_all(exp.Cast):
        target = cast.to
        operand = cast.this
        if (
            type(cast) is not exp.Cast
            or not isinstance(target, exp.DataType)
            or target.expressions
            or operand is None
            or any(value is not None for key, value in cast.args.items() if key not in {"this", "to"})
        ):
            casts.append(SourceCast(None, None))
            continue
        operand = operand.unnest()
        source = "unknown" if isinstance(operand, exp.Null) else _pg_cast_source(operand, column_argument)
        literal = operand.this if isinstance(operand, exp.Literal) and operand.is_string else None
        casts.append(SourceCast(source, _pg_cast_target(cast), literal))

    # Boolean grammar coerces operands to boolean without selecting an entry
    # in pg_operator. A source can still install an implicit cast for it.
    for operand in _boolean_operands(tree):
        value = operand.unnest()
        if isinstance(value, (*_BOOLEAN_EXPRESSIONS, exp.Boolean, exp.Null)):
            # Comparison operators in this list are separately proved.
            continue
        literal = value.this if isinstance(value, exp.Literal) and value.is_string else None
        casts.append(SourceCast(_pg_cast_source(value, column_argument), "boolean", literal, implicit=True))
    casts.extend(_common_result_casts(tree, column_argument))
    return tuple(dict.fromkeys(casts))


def extract_source_operators(
    tree: exp.Expression,
    *,
    sql: str,
    column_argument: Callable[[exp.Column], str | SourceColumnArgument | None] | None = None,
) -> tuple[SourceOperator, ...] | None:
    """Collect operators or decline reuse if PostgreSQL resolution is unproven."""
    operators = []
    binary_plus = 0
    for node in tree.walk():
        name = _PG_OPERATORS.get(type(node))
        if name is not None:
            if isinstance(node, exp.Neg) and isinstance(node.this, exp.Literal) and node.this.is_number:
                # PostgreSQL folds a leading minus on a numeric constant.
                continue
            if isinstance(node, exp.Add):
                binary_plus += 1
            if isinstance(node, (exp.Like, exp.ILike)) and node.args.get("negate"):
                name = "!" + name
            operands = tuple(arg.unnest() for arg in (node.this, node.expression) if arg is not None)
            operators.append(SourceOperator(
                name,
                tuple(
                    "unknown" if isinstance(arg, exp.Null) else _pg_cast_source(arg, column_argument)
                    for arg in operands
                ),
                tuple(arg.this if isinstance(arg, exp.Literal) and arg.is_string else None for arg in operands),
            ))
        elif isinstance(node, (exp.Binary, exp.Unary)) and not isinstance(node, _NON_OPERATOR_SYNTAX):
            return None
        elif isinstance(node, (exp.In, exp.Between, exp.Bracket, exp.AtTimeZone, exp.MatchAgainst)):
            return None
        elif isinstance(node, exp.Case) and node.this is not None:
            return None
        elif isinstance(node, exp.Join) and (node.args.get("using") or node.method == "NATURAL"):
            return None

    # SQLGlot drops unary plus, lowers the root symbols to routines, and
    # represents IS UNKNOWN as IS NULL even though only the former coerces.
    tokens = Dialect.get_or_raise("postgres").tokenize(sql)
    if sum(token.token_type is TokenType.PLUS for token in tokens) != binary_plus or any(
        token.token_type in (TokenType.PIPE_SLASH, TokenType.DPIPE_SLASH, TokenType.OPERATOR, TokenType.UNKNOWN)
        for token in tokens
    ):
        return None
    return tuple(dict.fromkeys(operators))


def _func_arg_nodes(node: exp.Func) -> list[exp.Expression]:
    if isinstance(node, exp.RowNumber):
        return []
    if isinstance(node, (exp.DateTrunc, exp.TimestampTrunc)):
        args = [node.args.get("unit"), node.this]
        zone = node.args.get("zone")
        if zone is not None:
            args.append(zone)
        return [arg for arg in args if arg is not None]
    if isinstance(node, exp.Log):
        return [arg for arg in (node.this, node.expression) if arg is not None]
    if isinstance(node, exp.Round):
        return [arg for arg in (node.this, node.args.get("decimals")) if arg is not None]
    if isinstance(node, (exp.Lag, exp.Lead)):
        return [
            arg for arg in (node.this, node.args.get("offset"), node.args.get("default"))
            if arg is not None
        ]
    if isinstance(node, exp.AggFunc) and isinstance(node.this, exp.Distinct):
        return list(node.this.expressions)
    if isinstance(node, exp.Anonymous):
        raw = list(node.expressions)
        if len(raw) == 1 and isinstance(raw[0], exp.Distinct):
            return list(raw[0].expressions)
        return raw
    return [
        arg for arg in node.iter_expressions()
        if not isinstance(arg, (exp.Order, exp.Where))
    ]


def _func_pg_name(node: exp.Func) -> str | None:
    if isinstance(node, exp.Anonymous):
        if isinstance(node.this, exp.Identifier):
            return _pg_identifier(node.this)
        return str(node.name).lower()
    if isinstance(node, (exp.DateTrunc, exp.TimestampTrunc)):
        return "date_trunc"
    rendered = node.sql(dialect="postgres").lstrip()
    match = _RENDERED_FUNC_RE.match(rendered)
    if match is None:
        return None
    quoted, bare = match.groups()
    return quoted if quoted is not None else bare.lower()


def extract_source_routines(
    tree: exp.Expression,
    *,
    sql: str,
    dialect: str = "postgres",
    column_argument: Callable[[exp.Column], str | SourceColumnArgument | None] | None = None,
) -> tuple[tuple[RoutineCall, ...], bool]:
    """Extract every routine invocation in ``tree`` with bound argument types.

    Returns ``(routines, has_unresolvable)``. ``has_unresolvable`` is True when
    a call shape or parser-lowered routine spelling cannot be mapped to a
    verifiable PostgreSQL routine call (fail closed).
    """
    routines: list[RoutineCall] = []
    handled_ids: set[int] = set()
    grammar_spellings: set[str] = set()
    reader = Dialect.get_or_raise(dialect)
    tokens = reader.tokenize(sql)
    token_spelling = {token.start: token.text.upper() for token in tokens}

    for node in tree.walk():
        if isinstance(node, _REFUSED_RECOGNISED):
            return (), True
        if isinstance(node, exp.WithinGroup):
            inner = node.this
            order = node.expression
            if not isinstance(inner, exp.Func) or not isinstance(order, exp.Order):
                return (), True
            schema, ok = _explicit_schema(inner)
            if not ok:
                return (), True
            name = _func_pg_name(inner)
            if not name:
                return (), True
            handled_ids.add(id(inner))
            direct_args = _func_arg_nodes(inner)
            ordered_args = [item.this for item in order.expressions]
            routines.append(RoutineCall(
                schema=schema,
                name=name,
                arg_types=tuple(_pg_arg_type(arg, column_argument) for arg in (*direct_args, *ordered_args)),
                is_aggregate=True,
            ))
            continue
        if not isinstance(node, exp.Func) or id(node) in handled_ids:
            continue
        if type(node) in _FUNCTION_SYNTAX:
            continue
        if type(node) is exp.If and isinstance(node.parent, exp.Case) and node.arg_key == "ifs":
            continue
        if isinstance(node, exp.Trim):
            # TRIM's grammar calls pg_catalog directly. Ordinary LTRIM/RTRIM
            # use source routine resolution even when parsed to the same AST.
            position = str(node.args.get("position") or "BOTH").upper()
            name = {"LEADING": "ltrim", "TRAILING": "rtrim"}.get(position, "btrim")
            spelling = token_spelling.get(node.meta.get("start"))
            schema = "pg_catalog"
            if spelling in {"LTRIM", "RTRIM"}:
                schema, ok = _explicit_schema(node)
                if not ok:
                    return (), True
                name = spelling.lower()
            args = [node.this] + ([node.expression] if node.expression is not None else [])
            routines.append(RoutineCall(
                schema=schema,
                name=name,
                arg_types=tuple(_pg_arg_type(arg, column_argument) for arg in args),
                is_aggregate=False,
            ))
            grammar_spellings.add("trim")
            continue
        if isinstance(node, exp.Extract):
            # PostgreSQL's grammar maps EXTRACT(field FROM expr) to pg_catalog.extract.
            routines.append(RoutineCall(
                schema="pg_catalog",
                name="extract",
                arg_types=("unknown", _pg_arg_type(node.expression, column_argument)),
                is_aggregate=False,
            ))
            grammar_spellings.add("extract")
            continue
        if isinstance(node, exp.Count):
            schema, ok = _explicit_schema(node)
            if not ok:
                return (), True
            if isinstance(node.this, exp.Star):
                args: list[exp.Expression] = []
            elif isinstance(node.this, exp.Distinct):
                args = list(node.this.expressions)
            else:
                args = [arg for arg in (node.this, *node.expressions) if arg is not None]
            routines.append(RoutineCall(
                schema=schema,
                name="count",
                arg_types=tuple(_pg_arg_type(arg, column_argument) for arg in args),
                is_aggregate=True,
            ))
            continue
        schema, ok = _explicit_schema(node)
        if not ok:
            return (), True
        name = _func_pg_name(node)
        if not name:
            return (), True
        args = _func_arg_nodes(node)
        routines.append(RoutineCall(
            schema=schema,
            name=name,
            arg_types=tuple(_pg_arg_type(arg, column_argument) for arg in args),
            is_aggregate=isinstance(node, exp.AggFunc),
        ))

    # The parser can lower routine spellings to syntax or operators, such as
    # NVL to COALESCE or DIV to integer division. Any function token whose
    # spelling did not survive as an extracted routine call fails closed.
    exact_names = {routine.name for routine in routines}
    folded_names = {routine.name.lower() for routine in routines} | grammar_spellings
    parser = reader.parser_class
    for token, following in zip(tokens, tokens[1:]):
        if following.token_type is not TokenType.L_PAREN:
            continue
        upper = token.text.upper()
        if upper not in parser.FUNCTIONS and upper not in parser.FUNCTION_PARSERS:
            continue
        if upper in _SYNTAX_SPELLINGS and token.token_type is not TokenType.IDENTIFIER:
            continue
        if token.token_type is TokenType.IDENTIFIER:
            if token.text not in exact_names:
                return (), True
        elif token.text.lower() not in folded_names:
            return (), True

    return tuple(dict.fromkeys(routines)), False


def nonstandard_functions(tree: exp.Expression | None) -> tuple[str, ...]:
    """The names of the non-standard functions ``tree`` calls, sorted."""
    if tree is None:
        return ()
    names: set[str] = set()
    for node in tree.walk():
        if isinstance(node, exp.Anonymous):
            if mathematical_function_name(node) not in _APPROVED:
                names.add(str(node.name).lower())
        elif isinstance(node, _SOURCE_IDENTITY_FUNCTIONS):
            names.add(node.sql_name().lower())
        elif isinstance(node, _REFUSED_RECOGNISED):
            names.add(node.key)
    return tuple(sorted(names))


def has_unresolved_source_function(
    tree: exp.Expression, *, sql: str, dialect: str,
) -> bool:
    """Whether a routine's implementation has yet to be proven repeatable.

    The parser's class and the binding allow-list identify a spelling, not
    the source routine selected for the actual argument types and search path.
    Without source verification, any routine call requires live evaluation.
    """
    routines, has_unresolvable = extract_source_routines(tree, sql=sql, dialect=dialect)
    return has_unresolvable or bool(routines)


__all__ = [
    "RoutineCall",
    "SETTING_KEY",
    "SourceCast",
    "SourceColumnArgument",
    "SourceOperator",
    "common_source_type",
    "extract_source_casts",
    "extract_source_operators",
    "extract_source_routines",
    "has_unresolved_source_function",
    "nonstandard_functions",
]
