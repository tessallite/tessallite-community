"""Parsing and validation for calculated-measure expressions (Phase 4A).

A calculated measure carries a SQL-flavoured expression like::

    safe_div(measure("gross_margin"), measure("sales"))

References to other measures use the ``measure("name")`` function form
(Q9=D in ``docs/archive/archive_phase-4-questions.md``).
At parse time we replace every ``measure("...")`` call with a placeholder
token, run the remainder through ``sqlglot``, and then validate that the
resulting AST is inside the function whitelist.

Only the *string form* is parsed here. Expansion into concrete SQL (using
the referenced measure's ``source_column_id`` and ``default_agg``) is the
responsibility of the query-router rewriter.

Also provides :func:`detect_cycles`, which takes a map of
``measure_id -> referenced_measure_ids`` and returns a list of cycles for
save-time rejection. Even though v1 is single-pass (calculated measures
can only reference ``standard`` / ``variant`` measures), we keep cycle
detection ready so the multi-pass v2 can reuse it.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable, Iterator
from uuid import UUID

from sqlglot import Dialect, exp
from sqlglot.errors import ParseError, TokenError

from shared.semantic.mathematical_functions import (
    mathematical_function_name,
    mathematical_function_names,
    validate_mathematical_tree,
)
from shared.semantic.sql_nodes import number, paren
from shared.sqlglot_compat import (
    SingleStatementError,
    UnsupportedByteLiteralError,
    has_only_one_projection,
    parse_single_statement,
    refuse_authored_byte_literals,
)


# Placeholder token template used to stand in for ``measure("name")``
# calls while sqlglot parses the rest of the expression. The regex allows
# any identifier characters plus dots / spaces in measure names.
_MEASURE_REF_RE = re.compile(
    r"measure\s*\(\s*(?P<quote>['\"])(?P<name>[^'\"]+)(?P=quote)\s*\)",
    re.IGNORECASE,
)
_MAX_EXPRESSION_LENGTH = 8192
_MAX_EXPRESSION_DEPTH = 128

# Placeholder inserted in the SQL text given to sqlglot. We embed the
# measure name as a bare identifier inside a backticked alias so sqlglot
# treats it as a column reference that we then post-process back into a
# MeasureReference.
_PLACEHOLDER_PREFIX = "__tessallite_measure_ref__"


# Functions we allow inside a calculated-measure expression.
#
#   - Arithmetic is covered via AST node kinds, not names.
#   - Whitelisted scalar functions below map to operations that work
#     uniformly across Postgres / BigQuery / Spark once sqlglot renders
#     the target dialect.
#   - ``safe_div`` / ``safe_ratio`` are Tessallite helpers: they expand
#     into ``CASE WHEN den = 0 THEN NULL ELSE num / den END`` at rewrite
#     time. We accept them as function calls here and defer the
#     expansion.
_ALLOWED_FUNCTIONS: frozenset[str] = frozenset({
    "coalesce", "nullif", "abs", "greatest", "least", "round",
    "safe_div", "safe_ratio",
}) | mathematical_function_names(include_volatile=False)

# Bug-7193: define exact arity for functions that have fixed signatures.
# safe_div and safe_ratio require exactly 2 arguments (numerator,
# denominator). Without this check, single-arg or 3-arg calls pass
# validation but survive as un-expanded SAFE_DIV(...) / SAFE_RATIO(...)
# tokens that fail late at the source database.
_FUNCTION_ARITY: dict[str, int] = {
    "safe_div": 2,
    "safe_ratio": 2,
}

# sqlglot models CASE WHEN and IF as Func subclasses, but they are
# structural control flow rather than scalar functions. Accept them
# unconditionally.
_STRUCTURAL_FUNC_TYPES: tuple[type, ...] = (
    exp.Array,
    exp.Case,
    exp.If,
)


# SQLGlot's SELECT projection grammar also accepts non-scalar constructs.
# Exclude them and anything that would evaluate outside the calculation.
_FORBIDDEN_NODE_TYPES: tuple[type, ...] = (
    exp.Alias,
    exp.Command,
    exp.Tuple,
    exp.Star,
    exp.Parameter,
    exp.Placeholder,
    exp.Subquery,
    exp.Window,
    exp.AggFunc,
    exp.Select,
    exp.From,
    exp.Join,
    exp.Where,
    exp.Group,
    exp.Having,
    exp.Order,
    exp.Union,
    exp.CTE,
)


class ExpressionValidationError(ValueError):
    """Raised when a calculated-measure expression fails parse/validation."""


@dataclass(frozen=True)
class MeasureReference:
    """A single ``measure("name")`` invocation found in an expression."""
    name: str
    placeholder: str


@dataclass(frozen=True)
class ParsedExpression:
    """Result of parsing and validating a calculated-measure expression.

    The AST is a sqlglot ``Expression`` with each ``measure("name")`` call
    replaced by a ``Column(_PLACEHOLDER_PREFIX + N)`` node. The rewriter
    uses :meth:`render_with_substitutions` to re-emit SQL after swapping
    placeholders for the underlying aggregated expressions.
    """
    original: str
    ast: exp.Expression
    references: tuple[MeasureReference, ...]

    @property
    def referenced_names(self) -> tuple[str, ...]:
        return tuple(r.name for r in self.references)


def parse_expression(expression: str) -> ParsedExpression:
    """Parse ``expression`` into a :class:`ParsedExpression`.

    Raises :class:`ExpressionValidationError` on any of:
      * empty / whitespace-only expression,
      * sqlglot syntax error,
      * input other than one scalar expression,
      * disallowed function call,
      * disallowed AST node kind (e.g. subquery, aggregate, window).
    """
    if not expression or not expression.strip():
        raise ExpressionValidationError("expression is empty")
    if len(expression) > _MAX_EXPRESSION_LENGTH:
        raise ExpressionValidationError(f"expression must be at most {_MAX_EXPRESSION_LENGTH} characters")
    try:
        return _parse_expression(expression)
    except RecursionError as exc:
        raise ExpressionValidationError("expression is too deeply nested; simplify it") from exc


def _parse_expression(expression: str) -> ParsedExpression:
    # Bug-6238 (F-015-43): the internal placeholder token must never appear in
    # the user's raw expression. If it did, the literal identifier would pass
    # ``_validate_ast`` (it is a member of ``valid_placeholders``) and, at
    # rewrite time, the substitution would expand BOTH the real
    # ``measure("x")`` reference AND the injected literal to the same physical
    # expression — silently computing the referenced measure twice. Reject the
    # reserved prefix up front so the collision can never form.
    if _PLACEHOLDER_PREFIX in expression:
        raise ExpressionValidationError(
            "expression contains a reserved internal token "
            f"({_PLACEHOLDER_PREFIX!r}); remove it"
        )

    try:
        rewritten, references = _replace_measure_refs(expression)
        wrapper = parse_single_statement(f"SELECT {rewritten}", read="postgres")
    except SingleStatementError as exc:
        raise ExpressionValidationError("expected exactly one calculated-measure expression") from exc
    except (ParseError, TokenError) as exc:
        try:
            refuse_authored_byte_literals(unparsed_sql=expression)
        except UnsupportedByteLiteralError as byte_exc:
            raise ExpressionValidationError(str(byte_exc)) from exc
        raise ExpressionValidationError(f"syntax error: {exc}") from exc

    try:
        refuse_authored_byte_literals(wrapper)
    except UnsupportedByteLiteralError as exc:
        raise ExpressionValidationError(str(exc)) from exc

    if not has_only_one_projection(wrapper):
        raise ExpressionValidationError("expected exactly one calculated-measure expression")

    ast = wrapper.expressions[0].pop()
    _validate_ast(ast, valid_placeholders={r.placeholder for r in references})

    return ParsedExpression(original=expression, ast=ast, references=tuple(references))


def measure_call_matches(expression: str) -> Iterator[re.Match[str]]:
    """Find DSL calls at SQL token boundaries, outside strings and comments."""
    for token in Dialect.get_or_raise("postgres").tokenize(expression):
        if token.text.lower() == "measure":
            match = _MEASURE_REF_RE.match(expression, token.start)
            if match is not None:
                yield match


def _replace_measure_refs(expression: str) -> tuple[str, list[MeasureReference]]:
    refs: list[MeasureReference] = []
    parts: list[str] = []
    start = 0
    for match in measure_call_matches(expression):
        name = match.group("name").strip()
        if not name:
            raise ExpressionValidationError(
                "measure() reference has an empty name"
            )
        placeholder = f"{_PLACEHOLDER_PREFIX}{len(refs)}"
        refs.append(MeasureReference(name=name, placeholder=placeholder))
        parts.extend((expression[start:match.start()], placeholder))
        start = match.end()
    parts.append(expression[start:])
    return "".join(parts), refs


def _validate_ast(ast: exp.Expression, *, valid_placeholders: set[str]) -> None:
    try:
        validate_mathematical_tree(ast)
    except ValueError as exc:
        raise ExpressionValidationError(str(exc)) from exc
    pending = [(ast, 0)]
    while pending:
        node, depth = pending.pop()
        if depth > _MAX_EXPRESSION_DEPTH:
            raise ExpressionValidationError("expression is too deeply nested; simplify it")
        pending.extend((child, depth + 1) for child in node.iter_expressions())

        if isinstance(node, _FORBIDDEN_NODE_TYPES):
            raise ExpressionValidationError(
                f"{type(node).__name__} is not allowed in calculated-measure "
                "expressions"
            )

        if isinstance(node, exp.Column):
            if not node.table and node.name in valid_placeholders:
                continue
            raise ExpressionValidationError(
                f"bare identifier {node.name!r} is not allowed; reference "
                'other measures via measure("name")'
            )

        if isinstance(node, _STRUCTURAL_FUNC_TYPES):
            continue

        if isinstance(node, exp.Cast) and isinstance(node.this, exp.IntDiv):
            continue

        if isinstance(node, exp.Anonymous):
            fn_name = str(node.this or "").lower()
            if fn_name == "measure":
                raise ExpressionValidationError(
                    'measure() references must use the form measure("name") with a non-empty quoted name'
                )
            if fn_name not in _ALLOWED_FUNCTIONS:
                raise ExpressionValidationError(
                    f"function {fn_name!r} is not in the allowed list"
                )
            # Bug-7193: enforce arity for functions with fixed signatures.
            expected_arity = _FUNCTION_ARITY.get(fn_name)
            if expected_arity is not None:
                actual_arity = len(list(node.expressions or []))
                if actual_arity != expected_arity:
                    raise ExpressionValidationError(
                        f"{fn_name} requires exactly {expected_arity} "
                        f"arguments, got {actual_arity}"
                    )
            continue

        if isinstance(node, exp.Func):
            fn_name = _func_name(node)
            if fn_name not in _ALLOWED_FUNCTIONS:
                raise ExpressionValidationError(
                    f"function {fn_name!r} is not in the allowed list"
                )
            continue


def _func_name(node: exp.Func) -> str:
    """Return a lowercase canonical name for a sqlglot Func node."""
    if hasattr(node, "sql_name"):
        try:
            return mathematical_function_name(node)
        except Exception:  # pragma: no cover — defensive
            pass
    return type(node).__name__.lower()


def numeric_dividend(value: exp.Expression) -> exp.Expression:
    """Promote integer arithmetic without adding decimal scale (Bug-13100)."""
    # The decimal point retains fractional division; unlike 1.0, 1. has
    # zero decimal scale in PostgreSQL and does not change exact rounding.
    # An additive numerator keeps its grouping before the multiplication:
    # printing ``a - b * 1.`` would change the value of ``(a - b) / c``.
    numerator = exp.Paren(this=value) if isinstance(value, (exp.Add, exp.Sub)) else value
    return exp.Mul(this=numerator, expression=exp.Literal.number("1."))


class _GeneratedAverage:
    """Marks a division that ``weighted_average`` built for a whole-number input.

    SQL text cannot carry it: a parsed comment can set only text or boolean
    node metadata, so an authored division never carries this marker.
    """

    def __copy__(self) -> _GeneratedAverage:
        return self

    def __deepcopy__(self, memo: dict) -> _GeneratedAverage:
        return self


_GENERATED_AVERAGE = _GeneratedAverage()
_AVERAGE_MARK = "tessallite_whole_number_average"


def weighted_average(
    total: exp.Expression,
    count: exp.Expression,
    *,
    input_type: str | None = None,
) -> exp.Paren:
    """Divide stored totals by counts, the same canonical expression for every target.

    A whole-number input divides ``CAST(total AS NUMERIC)``, PostgreSQL's own
    AVG of integers, and the division is marked as a generated average; any
    other input keeps its exact scale. The render boundary applies the
    target's whole-number AVG arithmetic to marked divisions only
    (``dialects.type_whole_number_averages``). The marker lives on the
    expression tree, so the average must reach the render boundary as a tree,
    never as SQL text.
    """
    from shared.aggregate_type_mapping import source_numeric_kind

    whole_number = source_numeric_kind(input_type, None) == ("integer", 0)
    if whole_number:
        scaled = exp.Cast(this=total, to=exp.DataType.build("NUMERIC"))
    else:
        scaled = numeric_dividend(total)
    divisor = exp.Nullif(this=count, expression=number(0))
    division = exp.Div(this=scaled, expression=divisor, typed=True, safe=False)
    if whole_number:
        division.meta[_AVERAGE_MARK] = _GENERATED_AVERAGE
    return paren(division)


def is_whole_number_average(node: exp.Expression) -> bool:
    """Whether ``node`` is a whole-number average built by ``weighted_average``.

    Only the builder's marker decides: an authored division of the same shape,
    such as ``CAST(SUM(a) AS NUMERIC) / NULLIF(SUM(b), 0)``, is not an average.
    """
    return (
        isinstance(node, exp.Div)
        and node.meta.get(_AVERAGE_MARK) is _GENERATED_AVERAGE
    )


def release_whole_number_average(node: exp.Div) -> exp.Expression:
    """Remove the marker from ``node`` and return the whole-number total it divides."""
    node.meta.pop(_AVERAGE_MARK, None)
    return node.this.this


def stored_weighted_average(
    stored_sum: exp.Expression,
    stored_count: exp.Expression,
    *,
    input_type: str | None,
    rolled_up: bool,
) -> exp.Paren:
    """Build the AVG of stored SUM/count columns for probes and serving.

    The expression is canonical: the target's arithmetic is applied only at
    the render boundary, and the connection's measured profile decides whether
    the result matches the source's AVG (constitution 2.2, 4.15, 4.17).
    """
    total = exp.Sum(this=stored_sum) if rolled_up else stored_sum
    count = exp.Sum(this=stored_count) if rolled_up else stored_count
    return weighted_average(total, count, input_type=input_type)


def guard_query_divisions(ast: exp.Expression) -> exp.Expression:
    """A division in a query is numeric and gives an empty value for a zero divisor.

    Every division of a nested calculation is treated the same way, so a ratio
    of two counts is not cut to a whole number and the result does not depend
    on which route answers the query.
    """
    ast = ast.copy()
    for node in reversed(list(ast.walk())):
        if isinstance(node, exp.Div):
            if node.args.get("typed") and isinstance(node.expression, exp.Nullif):
                # A weighted average or an earlier pass already carries the
                # governed numerator and zero guard.
                continue
            node.set("this", numeric_dividend(node.this.copy()))
            node.set("expression", exp.Nullif(this=node.expression.copy(), expression=exp.Literal.number(0)))
            node.set("typed", True)
    return ast


def expand_safe_helpers(ast: exp.Expression) -> exp.Expression:
    """Rewrite safe_div(num, den) / safe_ratio(num, den) into
    ``CASE WHEN den = 0 THEN NULL ELSE num * 1. / den END``
    and promote every bare ``/`` (Div node) to fractional division.

    Bug-6221 (F-015-26): PostgreSQL integer division truncates toward zero
    (``SUM(int)`` is bigint, and bigint / bigint yields bigint), so
    ``safe_div(measure("gm"), measure("sales"))`` with integer measures
    returned 0 or 1 instead of the correct fractional value. A numeric unit
    preserves that promotion without the extra decimal scale of ``1.0``.

    Kept in ``shared`` so the query-router rewriter and the optimiser's
    CTAS emitters produce the same NULL-on-zero expansion for calculated
    measures.
    """
    def _rewrite(node: exp.Expression) -> exp.Expression:
        if isinstance(node, exp.Anonymous):
            name = str(node.this or "").lower()
            if name in ("safe_div", "safe_ratio"):
                args = list(node.expressions or [])
                if len(args) == 2:
                    num, den = args
                    return exp.Case(
                        ifs=[
                            exp.If(
                                this=exp.EQ(this=den.copy(), expression=exp.Literal.number(0)),
                                true=exp.Null(),
                            )
                        ],
                        default=exp.Div(
                            this=numeric_dividend(num.copy()),
                            expression=den.copy(),
                            typed=True,
                        ),
                    )
        # Bug-6221: coerce bare division (``/`` operator) to float.
        if isinstance(node, exp.Div):
            if node.args.get("typed") and isinstance(node.expression, exp.Nullif):
                return node
            return exp.Div(
                this=numeric_dividend(node.this.copy()),
                expression=node.expression.copy(),
                typed=True,
            )
        return node

    def _rewrite_bottom_up(node: exp.Expression) -> exp.Expression:
        """Walk the AST bottom-up so nested divisions are ALL coerced.

        Bug-6221 refinement: sqlglot's ``transform`` is top-down and skips
        children of replaced nodes. For nested divisions like ``(a / b) / c``,
        a single top-down pass coerces the outer Div but leaves the inner
        ``a / b`` uncoerced. This manual bottom-up traversal processes
        children first, then the parent, so every Div at every depth
        receives numeric promotion exactly once.
        """
        # Process each child bottom-up first
        for key in list(node.arg_types.keys()):
            val = node.args.get(key)
            if isinstance(val, exp.Expression):
                new_val = _rewrite_bottom_up(val)
                if new_val is not val:
                    node.set(key, new_val)
            elif isinstance(val, list):
                new_list = []
                changed = False
                for item in val:
                    if isinstance(item, exp.Expression):
                        new_item = _rewrite_bottom_up(item)
                        new_list.append(new_item)
                        if new_item is not item:
                            changed = True
                    else:
                        new_list.append(item)
                if changed:
                    node.args[key] = new_list
        # Then rewrite self
        return _rewrite(node)

    return _rewrite_bottom_up(ast.copy())


# ---------------------------------------------------------------------------
# Cycle detection
# ---------------------------------------------------------------------------


def detect_cycles(
    dependency_map: dict[UUID, Iterable[UUID]],
) -> list[list[UUID]]:
    """Return all simple cycles in a ``measure_id -> references`` map.

    Uses an iterative coloured DFS (white / grey / black). A node is grey
    while it is on the current recursion stack and black once fully
    explored. A back-edge to a grey node is a cycle; an edge to a black
    node is a shared sub-DAG (e.g. the second arm of a diamond A->B, A->C,
    B->D, C->D) and is correctly ignored. Returns a list of cycles; each
    cycle is a list of measure ids ending where it began. An empty list
    means the graph is a DAG.
    """
    WHITE, GREY, BLACK = 0, 1, 2
    cycles: list[list[UUID]] = []
    colour: dict[UUID, int] = {}

    def _visit(start: UUID) -> None:
        # Each frame is (node, iterator-over-its-neighbours). The explicit
        # ``stack`` of node ids mirrors the recursion path so a back-edge can
        # be sliced into a readable cycle.
        path: list[UUID] = [start]
        path_pos: dict[UUID, int] = {start: 0}
        colour[start] = GREY
        frames: list[tuple[UUID, "object"]] = [
            (start, iter(dependency_map.get(start, ())))
        ]
        while frames:
            node, it = frames[-1]
            advanced = False
            for nbr in it:
                state = colour.get(nbr, WHITE)
                if state == GREY:
                    # Back-edge to a node on the current path -> cycle.
                    idx = path_pos[nbr]
                    cycles.append(path[idx:] + [nbr])
                elif state == WHITE:
                    colour[nbr] = GREY
                    path_pos[nbr] = len(path)
                    path.append(nbr)
                    frames.append((nbr, iter(dependency_map.get(nbr, ()))))
                    advanced = True
                    break
                # state == BLACK: already fully explored, shared DAG node.
            if not advanced:
                colour[node] = BLACK
                path.pop()
                path_pos.pop(node, None)
                frames.pop()

    for root in dependency_map.keys():
        if colour.get(root, WHITE) == WHITE:
            _visit(root)
    return cycles
