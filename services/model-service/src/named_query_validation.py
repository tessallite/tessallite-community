"""Create/update-time validation helpers for Named Query definitions.

Pure, unit-testable logic shared by the model-service authoring API
(``api/named_queries.py``): the definition is MODEL-BOUND semantic SQL over the
model's logical surface (model slug + measures + dimensions), never raw dialect
SQL. Dialect is compiled at refresh/execute time by the query-router via
sqlglot (SQL rule 1).

Responsibilities (spec §5.1):
1. Read-only SQL shape validation shared by Named Query and Named List authoring.
2. Reject ``@`` references inside definitions (a Named Query reference inside
   a definition would recurse at query time; the definition must be plain
   model SQL).
3. Derive ``output_columns`` + ``shape`` from the parsed definition AST and
   the fields bound by the router:
   ``shape == 'aggregated'`` when the query has GROUP BY or an aggregate
   function in the projection/HAVING, else ``projection``.
   Output types are best-effort (the refresh-time row manifest is the
   authoritative record of physical column types).
4. Caps: column width checked against the effective column cap (reject,
   never truncate).
"""
from __future__ import annotations

from typing import Any

import sqlglot
from sqlglot import exp

from shared.type_family import NamedQueryOutputType, named_query_output_type
from shared.sqlglot_compat import (
    SingleStatementError,
    UnsupportedByteLiteralError,
    contains_write_expression,
    parse_single_statement,
    refuse_authored_byte_literals,
)

# SELECT-clause positions in which an aggregate makes the shape 'aggregated'.
_AGG_FUNC_NAMES = {
    "SUM", "COUNT", "AVG", "MIN", "MAX", "COUNT_DISTINCT", "COUNTDISTINCT",
    "APPROX_COUNT_DISTINCT", "MEDIAN", "STDDEV", "STDDEV_POP", "STDDEV_SAMP",
    "VARIANCE", "VAR_POP", "VAR_SAMP", "ANY_VALUE", "ARRAY_AGG",
    "STRING_AGG", "PERCENTILE_CONT", "PERCENTILE_DISC",
}


class NamedQueryValidationError(ValueError):
    """A definition-level violation, surfaced as a 400 to the caller."""


def _strip_quotes(name: str) -> str:
    """Strip SQL identifier quoting from a resolved select name."""
    n = (name or "").strip()
    if len(n) >= 2 and n[0] in ('"', "`", "[") and n[-1] in ('"', "`", "]"):
        return n[1:-1]
    return n


def contains_parameter_reference(sql: str) -> bool:
    """True when the definition references an ``@name`` placeholder.

    Named Query definitions are plain model SQL; an ``@`` reference inside a
    definition would either fail to bind or recurse at query time.
    """
    # A bare `@` outside a string literal/comment. Token-level check via the
    # sqlglot lexer keeps `@` inside literals/identifiers untouched.
    try:
        tokens = sqlglot.Dialect.get_or_raise("postgres").tokenize(sql or "")
    except Exception:  # pragma: no cover - lexer robustness
        return "@" in (sql or "")
    from shared.sqlglot_math import is_absolute_operator

    for index, tok in enumerate(tokens):
        if tok.token_type.name == "PARAMETER" and not is_absolute_operator(tokens, index):
            return True
    return False


def parse_read_only_query(sql: str) -> exp.Query:
    """Parse one authored SQL query and refuse write expressions at any depth."""
    from shared.sqlglot_math import register_mathematical_patches

    register_mathematical_patches()
    stripped = (sql or "").strip()
    if not stripped:
        raise NamedQueryValidationError("definition_sql must not be empty")
    try:
        ast = parse_single_statement(stripped, read="postgres")
    except SingleStatementError as exc:
        raise NamedQueryValidationError("definition_sql must be a single statement") from exc
    except (sqlglot.errors.ParseError, sqlglot.errors.TokenError) as exc:
        try:
            refuse_authored_byte_literals(unparsed_sql=stripped)
        except UnsupportedByteLiteralError as byte_exc:
            raise NamedQueryValidationError(str(byte_exc)) from exc
        raise NamedQueryValidationError(f"definition_sql could not be parsed: {exc}") from exc
    try:
        refuse_authored_byte_literals(ast)
    except UnsupportedByteLiteralError as exc:
        raise NamedQueryValidationError(str(exc)) from exc
    if not isinstance(ast, exp.Query) or contains_write_expression(ast):
        raise NamedQueryValidationError(
            "definition_sql must be a read-only SELECT statement. DML and DDL are not allowed."
        )
    return ast


def parse_definition(sql: str) -> exp.Select:
    """Named Queries use a single SELECT at the root."""
    ast = parse_read_only_query(sql)
    if not isinstance(ast, exp.Select):
        raise NamedQueryValidationError("definition_sql must be a single SELECT statement")
    return ast


def derive_shape(ast: exp.Select) -> str:
    """'aggregated' when GROUP BY or an aggregate in projection/HAVING."""
    if ast.args.get("group"):
        return "aggregated"
    # Only the TOP-LEVEL projection and HAVING decide the shape — an
    # aggregate inside a subquery does not make the outer result aggregated.
    roots = list(ast.expressions)
    having = ast.args.get("having")
    if having is not None:
        roots.append(having)
    for root in roots:
        for node in root.walk():
            if isinstance(node, exp.AggFunc):
                return "aggregated"
            # User-defined aggregate-ish functions render as Anonymous funcs.
            if isinstance(node, (exp.Anonymous, exp.Func)):
                name = (node.name or "").upper()
                if name in _AGG_FUNC_NAMES:
                    return "aggregated"
    return "projection"


def _output_name(expr_node: exp.Expression) -> str:
    alias = getattr(expr_node, "alias", None)
    if alias:
        return _strip_quotes(alias)
    # Column reference: its name; anything else renders as its SQL text.
    if isinstance(expr_node, exp.Column):
        return _strip_quotes(expr_node.name)
    sql_text = expr_node.sql(dialect="postgres")
    return _strip_quotes(sql_text)


def _is_aggregate_expr(expr_node: exp.Expression) -> bool:
    # Unwrap an alias (``SUM(x) AS y`` parses as Alias(Sum(...))).
    if isinstance(expr_node, exp.Alias):
        return _is_aggregate_expr(expr_node.this)
    if isinstance(expr_node, exp.AggFunc):
        return True
    if isinstance(expr_node, (exp.Anonymous, exp.Func)):
        return (expr_node.name or "").upper() in _AGG_FUNC_NAMES
    return False


def _output_type_for(
    projection: exp.Expression,
    *,
    dimension_types: dict[str, str],
    measure_names: set[str],
) -> str:
    """Best-effort output type for one select item."""
    if _is_aggregate_expr(projection):
        return NamedQueryOutputType.NUMBER.value
    expression = projection.this if isinstance(projection, exp.Alias) else projection
    if isinstance(expression, exp.Column):
        key = expression.name.lower()
        if key in dimension_types:
            return named_query_output_type(dimension_types[key]).value
        if key in measure_names:
            return NamedQueryOutputType.NUMBER.value
    # Unresolvable expression — best-effort "string"; the refresh-time
    # manifest is the authoritative record of physical types.
    return NamedQueryOutputType.STRING.value


def derive_output_columns(
    ast: exp.Select,
    *,
    dimension_types: dict[str, str],
    measure_names: set[str],
) -> list[dict[str, str]]:
    """Derive ``[{name, type}]`` from the parsed select list.

    ``dimension_types`` is ``{lowercase_dimension_name: bound_data_type}``;
    ``measure_names`` is ``{lowercase_measure_name}``. Star projections get a
    single ``*`` placeholder column (the refresh manifest unrolls the real
    list from the target catalogue).
    """
    out: list[dict[str, str]] = []
    for sel in ast.expressions:
        if isinstance(sel, exp.Star):
            out.append({"name": "*", "type": NamedQueryOutputType.STRING.value})
            continue
        out.append({
            "name": _output_name(sel),
            "type": _output_type_for(
                sel,
                dimension_types=dimension_types,
                measure_names=measure_names,
            ),
        })
    return out


def derive_definition_metadata(
    definition_sql: str,
    *,
    dimension_types: dict[str, str],
    measure_names: set[str],
) -> dict[str, Any]:
    """Validate the definition and derive its shape and output columns.

    Raises ``NamedQueryValidationError`` on any violation. Returns
    ``{"shape": ..., "output_columns": [...]}``.
    """
    if contains_parameter_reference(definition_sql):
        raise NamedQueryValidationError(
            "definition_sql must not reference @ placeholders — a Named Query "
            "definition is plain model SQL and cannot reference other named "
            "objects."
        )
    ast = parse_definition(definition_sql)
    shape = derive_shape(ast)
    output_columns = derive_output_columns(
        ast,
        dimension_types=dimension_types,
        measure_names=measure_names,
    )
    return {"shape": shape, "output_columns": output_columns}


def check_column_cap(
    output_columns: list[dict[str, str]],
    *,
    effective_column_cap: int,
) -> None:
    """Reject (never truncate) when the projection exceeds the column cap.

    This authoring check counts explicit output columns. A star projection
    has unknown width and is not counted here. Refresh does not call this
    helper or enforce a manifest-width cap.
    """
    names = [c.get("name", "") for c in output_columns]
    if "*" in names:
        return
    if len(names) > effective_column_cap:
        raise NamedQueryValidationError(
            f"Named Query projects {len(names)} columns, exceeding the "
            f"named_query.max_columns cap of {effective_column_cap}. "
            f"Narrow the projection or raise the cap."
        )
