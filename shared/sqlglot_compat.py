"""Shared sqlglot dialect patches for gaps in sqlglot 30.x.

Bug-982: BigQuery has no aggregate (GROUP BY) exact quantile. Its
``PERCENTILE_CONT`` / ``PERCENTILE_DISC`` are analytic-only (they require an
``OVER()`` clause) and the only aggregate quantile is the APPROXIMATE
``APPROX_QUANTILES``. The rendering of an ordered-set percentile for BigQuery is
therefore **capability-selected**:

- EXACT mode (the default) rewrites the whole statement to the exact analytic
  form ``PERCENTILE_CONT|PERCENTILE_DISC(col, frac IGNORE NULLS)
  OVER (PARTITION BY <grain>)`` with ``SELECT DISTINCT`` and no ``GROUP BY``
  (``rewrite_bigquery_exact_quantiles``). When the statement shape cannot be
  rendered exactly, it raises the typed :class:`ExactQuantileUnavailable`
  (reason ``EXACT_QUANTILE_UNAVAILABLE``) so the caller routes on it rather than
  silently returning an approximate number.
- APPROX mode (explicit caller opt-in) keeps the ``APPROX_QUANTILES`` generator
  transform (``_bq_within_group_sql``).

The exact rewrite is a whole-statement operation (it must add the PARTITION BY
grain and dedupe the per-row analytic), so it runs before the generator on the
sqlglot AST; the generator-level ``_bq_within_group_sql`` transform is used only
for the APPROX path and, in EXACT mode, fails closed if a percentile
``WITHIN GROUP`` node ever survives to generation.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from decimal import Decimal, ROUND_HALF_UP

from sqlglot import Dialect, exp, parse, transforms
from sqlglot.tokens import Token, TokenType
from shared.sqlglot_math import register_mathematical_patches
from sqlglot.dialects.bigquery import BigQuery as _BigQueryDialect
from sqlglot.dialects.spark import Spark as _SparkDialect
from sqlglot.dialects.postgres import Postgres as _PostgresDialect
from sqlglot.dialects.tsql import TSQL as _TSQLDialect


class SingleStatementError(ValueError):
    """The SQL did not contain exactly one statement."""


def require_single_statement(trees: list[exp.Expression | None]) -> exp.Expression:
    """Return the only parsed statement, ignoring empty segments and comment tails."""
    statements = [tree for tree in trees if tree is not None and not isinstance(tree, exp.Semicolon)]
    if len(statements) != 1:
        raise SingleStatementError(f"Expected exactly one SQL statement, got {len(statements)}")
    return statements[0]


def parse_single_statement(sql: str, *, read: str) -> exp.Expression:
    return require_single_statement(parse(sql, read=read))


def contains_write_expression(statement: exp.Expression) -> bool:
    """Detect statements that can write or lock, including inside a SELECT."""
    return statement.find(
        exp.DML, exp.DDL, exp.Command, exp.Transaction,
        exp.Into, exp.Grant, exp.Revoke, exp.Lock, exp.LockingStatement,
    ) is not None


def has_only_one_projection(tree: exp.Expression) -> bool:
    """Check the shape of a SELECT used to parse a modeller's expression."""
    return (
        isinstance(tree, exp.Select)
        and len(tree.expressions) == 1
        and not any(value for key, value in tree.args.items() if key != "expressions")
    )


class SimilarToUnavailable(ValueError):
    """PostgreSQL SIMILAR TO cannot be preserved by the target regex engine."""


def _portable_similar_class(pattern: str, start: int, escape: str) -> tuple[str, int]:
    """Accept only class syntax with the same meaning in RE2 and Java regex."""
    end = pattern.find("]", start + 1)
    if end < 0:
        raise SimilarToUnavailable("an unterminated SIMILAR TO character class")
    members = pattern[start + 1:end]
    literals = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 _.,/"
    if escape == "]":
        raise SimilarToUnavailable("SIMILAR TO character class on this source")
    if escape:
        normalised: list[str] = []
        index = 0
        while index < len(members):
            char = members[index]
            if char == escape:
                index += 1
                if (index == len(members) or members[index] not in literals
                        or members[index].isalnum()):
                    raise SimilarToUnavailable("SIMILAR TO character class on this source")
                char = members[index]
            normalised.append(char)
            index += 1
        members = "".join(normalised)
    negated = members.startswith("^")
    if negated:
        members = members[1:]
    if not members:
        raise SimilarToUnavailable("SIMILAR TO character class on this source")
    index = 0
    while index < len(members):
        char = members[index]
        if char not in literals:
            raise SimilarToUnavailable("SIMILAR TO character class on this source")
        if index + 1 < len(members) and members[index + 1] == "-":
            if index + 2 == len(members):
                raise SimilarToUnavailable("SIMILAR TO character class on this source")
            last = members[index + 2]
            if not (("a" <= char <= last <= "z") or ("A" <= char <= last <= "Z")
                    or ("0" <= char <= last <= "9")):
                raise SimilarToUnavailable("SIMILAR TO character class on this source")
            index += 3
        else:
            index += 1
    return "[" + ("^" if negated else "") + members + "]", end


def similar_to_pattern(pattern: str, escape: str, *, portable: bool = False) -> str:
    """Convert SQL wildcards and preserve supported regex operators and classes.

    The caller supplies whole-string anchoring. Snowflake's REGEXP_LIKE already
    anchors; RE2 and Java regex searches require explicit anchors.
    """
    if len(escape) > 1:
        raise SimilarToUnavailable("a SIMILAR TO escape longer than one character")
    out: list[str] = []
    in_class = False
    class_start = 0
    index = 0
    while index < len(pattern):
        char = pattern[index]
        if escape and char == escape:
            index += 1
            if index == len(pattern):
                raise SimilarToUnavailable("a SIMILAR TO pattern ending in its escape character")
            char = pattern[index]
            if char.isalnum() or char == '"':
                raise SimilarToUnavailable("PostgreSQL regex extensions in SIMILAR TO")
            special = r"\.^$|?*+()[]{}" + ("-" if in_class else "")
            out.append("\\" + char if char in special else char)
        elif in_class:
            if char == "[" and index + 1 < len(pattern) and pattern[index + 1] in ":.=":
                marker = pattern[index + 1] + "]"
                end = pattern.find(marker, index + 2)
                if end < 0:
                    raise SimilarToUnavailable("an unterminated SIMILAR TO character class")
                out.append(pattern[index:end + 2])
                index = end + 1
            else:
                # When backslash is not the SQL escape it is a literal class
                # member, not a target-regex escape such as \d.
                out.append("\\\\" if char == "\\" and escape != "\\" else char)
                if char == "]" and index > class_start + (pattern[class_start] == "^"):
                    in_class = False
        elif char == "[":
            if portable:
                converted, index = _portable_similar_class(pattern, index, escape)
                out.append(converted)
            else:
                in_class = True
                class_start = index + 1
                out.append(char)
        elif char == "%":
            out.append(".*")
        elif char == "_":
            out.append(".")
        elif char in r"\.^$":
            out.append("\\" + char)
        elif (char == "(" and index + 1 < len(pattern)
              and pattern[index + 1] == "?" and escape != "?"):
            raise SimilarToUnavailable("SIMILAR TO regex group extensions on this source")
        else:
            out.append(char)
        index += 1
    if in_class:
        raise SimilarToUnavailable("an unterminated SIMILAR TO character class")
    return "(" + "".join(out) + ")"


def rewrite_similar_to(tree: exp.Expression, target_dialect: str) -> exp.Expression:
    """Lower PostgreSQL SIMILAR TO at the one dialect-render boundary."""
    if target_dialect not in {"bigquery", "spark", "tsql"}:
        return tree
    for node in reversed(list(tree.walk())):
        if isinstance(node, exp.Escape) and isinstance(node.this, exp.SimilarTo):
            similar, escape = node.this, node.expression
        elif isinstance(node, exp.SimilarTo) and not isinstance(node.parent, exp.Escape):
            similar, escape = node, None
        else:
            continue
        if target_dialect == "tsql":
            raise SimilarToUnavailable("SIMILAR TO on SQL Server; this source has no equivalent operator")
        pattern = similar.expression
        if isinstance(escape, exp.Null):
            pattern = exp.Null()
        if isinstance(pattern, exp.Null):
            regex = exp.Null()
        else:
            if not isinstance(pattern, exp.Literal) or not pattern.is_string:
                raise SimilarToUnavailable("SIMILAR TO with a nonliteral pattern; use a literal pattern")
            if escape is not None and (not isinstance(escape, exp.Literal) or not escape.is_string):
                raise SimilarToUnavailable("SIMILAR TO with a nonliteral escape; use a literal escape character")
            converted = similar_to_pattern(
                pattern.this, escape.this if escape is not None else "\\", portable=True,
            )
            # DOTALL makes % and _ span newlines. \A and \z avoid the
            # before-final-newline ambiguity of ^ and $ in Java regex.
            regex = exp.Literal.string(r"(?s)\A" + converted + r"\z")
        replacement = exp.RegexpLike(this=similar.this.copy(), expression=regex)
        if node is tree:
            tree = replacement
        else:
            node.replace(replacement)
    return tree


def _tsql_round_sql(generator, expression: exp.Round) -> str:
    """T-SQL requires ROUND's precision argument even for integer rounding."""
    return generator.func(
        "ROUND", expression.this, expression.args.get("decimals") or exp.Literal.number(0),
    )


_TSQLDialect.Generator.TRANSFORMS[exp.Round] = _tsql_round_sql


def postgres_text_literal(node: exp.Expression) -> exp.Expression:
    """PostgreSQL E strings are decoded text, not another dialect's bytes."""
    return (exp.Literal.string(node.this)
            if isinstance(node, exp.ByteString) and not node.args.get("is_bytes") else node)


def _postgres_text_sql(generator, node: exp.ByteString) -> str:
    literal = postgres_text_literal(node)
    return generator.sql(literal) if literal is not node else generator.bytestring_sql(node)


class UnsupportedByteLiteralError(ValueError):
    """An authored byte literal cannot enter canonical SQL or a saved expression."""


def refuse_authored_byte_literals(
    tree: exp.Expression | None = None, *, unparsed_sql: str | None = None,
    tokens: list[Token] | None = None,
) -> None:
    """Refuse actual byte literals, leaving escaped text and authored casts alone.

    The token fallback also catches byte prefixes when a dialect's parser
    rejects the input. PostgreSQL bit and hex strings have distinct token types.
    """
    authored = (
        any(isinstance(node, exp.ByteString) and node.args.get("is_bytes") for node in tree.walk())
        if tree is not None else False
    )
    if not authored and unparsed_sql is not None:
        if tokens is None:
            try:
                tokens = Dialect.get_or_raise("bigquery").tokenize(unparsed_sql)
            except Exception:
                tokens = []  # Keep the original parser error if fallback tokenization fails.
        authored = any(
            token.token_type == TokenType.BYTE_STRING
            and unparsed_sql[token.start:token.start + 1].lower() == "b"
            for token in tokens
        )
        if not authored:
            authored = any(
                prefix.token_type == TokenType.VAR
                and prefix.text.lower() in {"b", "rb", "br"}
                and literal.token_type == TokenType.STRING
                and literal.start == prefix.end + 1
                for prefix, literal in zip(tokens, tokens[1:])
            )
    if authored:
        raise UnsupportedByteLiteralError(
            "Byte literals are not supported; use CAST('...' AS BINARY) "
            "or a hex function of the source."
        )


EXACT_QUANTILE_UNAVAILABLE = "EXACT_QUANTILE_UNAVAILABLE"


class ExactQuantileUnavailable(Exception):
    """Raised when an EXACT percentile cannot be rendered for the target dialect
    and statement shape, so the caller must route to an exact plan or surface a
    typed error — never a silent approximation (Bug-982, spec §5.8 / Gap F).

    Carries a stable ``reason`` code (``EXACT_QUANTILE_UNAVAILABLE``) and a safe,
    modeller-facing message (no physical column names, credentials, or security
    detail).
    """

    reason = EXACT_QUANTILE_UNAVAILABLE

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class ExactDecimalUnavailable(ValueError):
    """The target cannot represent an exact SQL decimal without rounding."""


def exact_decimal_literal(token: str) -> exp.Cast:
    """Type a validated SQL decimal from its text, without a float conversion.

    Intrinsic precision/scale keep the literal exact on targets whose plain
    DECIMAL has a scale of zero. The explicit shape survives canonical SQL
    serialization, so the BigQuery generator can recognize the same literal.
    """
    value = Decimal(token)
    if not value.is_finite():
        raise ValueError("An exact decimal literal must be finite")
    digits, exponent = value.as_tuple().digits, value.as_tuple().exponent
    scale = max(-exponent, 0)
    precision = max(len(digits) + max(exponent, 0), scale, 1)
    return exp.Cast(
        this=exp.Literal.string(token),
        to=exp.DataType.build(f"DECIMAL({precision},{scale})"),
    )


def _intrinsic_exact_decimal_value(expression: exp.Cast) -> Decimal | None:
    """Recognize the existing exact-literal shape after canonical serialization."""
    literal, target = expression.this, expression.args.get("to")
    if isinstance(literal, exp.Literal) and literal.is_string:
        try:
            intrinsic = exact_decimal_literal(literal.this)
        except (ValueError, ArithmeticError):
            intrinsic = None
        if intrinsic is not None and target == intrinsic.args["to"]:
            return Decimal(literal.this)
    return None


def _spark_exact_decimal_cast_sql(generator, expression: exp.Cast) -> str:
    """Do not let Spark's bounded common decimal overflow an integer operand."""
    value_node = expression
    while isinstance(value_node.parent, (exp.Neg, exp.Paren, exp.Alias)):
        value_node = value_node.parent
    parent = value_node.parent
    other = None
    if isinstance(parent, (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE)):
        other = parent.right if parent.left is value_node else parent.left
    elif isinstance(parent, (exp.In, exp.Between)) and parent.this is not value_node:
        other = parent.this
    elif isinstance(parent, exp.Select) and value_node in parent.expressions:
        subquery = parent.parent
        if isinstance(subquery, exp.Subquery) and isinstance(subquery.parent, exp.In):
            other = subquery.parent.this
    # Canonical filter owners preserve the bound integer type explicitly.
    # An identical decimal cast can be authored in a projection or UDA; its
    # syntax alone says nothing about the type of another operand.
    # Spark's native decimal widths for signed integer types. Bound integer
    # fields are preserved as BIGINT; authored narrower casts keep their type.
    integer_precisions = {
        exp.DType.TINYINT: 3, exp.DType.SMALLINT: 5,
        exp.DType.INT: 10, exp.DType.BIGINT: 20,
    }
    operands = [parent.this, *parent.expressions] if isinstance(parent, exp.In) else [other]
    unwrapped = []
    for operand in operands:
        while isinstance(operand, (exp.Paren, exp.Neg)):
            operand = operand.this
        unwrapped.append(operand)
    integer_precision = max((
        integer_precisions.get(operand.to.this, 0)
        for operand in unwrapped if isinstance(operand, exp.Cast)
    ), default=0)
    if integer_precision and _intrinsic_exact_decimal_value(expression) is not None:
        precision, scale = (int(param.this.this) for param in expression.to.expressions)
        integral_digits = max(integer_precision, precision - scale)
        if isinstance(parent, exp.In):
            # Bug-12084: IN coerces the whole list to one common decimal,
            # unlike separate binary comparisons. A sibling with more
            # integral digits can overflow at another sibling's scale.
            for member in unwrapped:
                if isinstance(member, exp.Cast) and member.to.this == exp.DType.DECIMAL:
                    shape = member.to.expressions
                    p = int(shape[0].this.this) if shape else 10
                    s = int(shape[1].this.this) if len(shape) > 1 else 0
                    integral_digits, scale = max(integral_digits, p - s), max(scale, s)
                elif isinstance(member, exp.Literal) and not member.is_string:
                    value = Decimal(member.this)
                    digits, exponent = value.as_tuple().digits, value.as_tuple().exponent
                    integral_digits = max(integral_digits, len(digits) + exponent)
                    scale = max(scale, -exponent)
        # Native Spark type limits: BIGINT promotes to DECIMAL(20,0), then
        # decimal comparison/IN coercion caps the common precision at 38.
        # A cast or an uncast literal with too much scale can therefore turn
        # matching integers into NULL (or throw in ANSI mode).
        if integral_digits + scale > 38:
            raise ExactDecimalUnavailable(
                "Spark cannot guarantee an exact integer comparison with the "
                "requested SQL decimal literal; an overflowing comparison was not run."
            )
    return generator.cast_sql(expression)


_SparkDialect.Generator.TRANSFORMS[exp.Cast] = _spark_exact_decimal_cast_sql


_LITERAL_PROBE_DECIMAL = ContextVar("literal_probe_decimal", default=False)


@contextmanager
def literal_probe_decimal_casts():
    """Render only fixed connection-behaviour literals with native BQ exact types."""
    token = _LITERAL_PROBE_DECIMAL.set(True)
    try:
        yield
    finally:
        _LITERAL_PROBE_DECIMAL.reset(token)


def bigquery_exact_decimal_type(value: Decimal) -> str | None:
    """The narrowest BigQuery type that holds ``value`` exactly, or None."""
    parts = value.as_tuple()
    digits, exponent = list(parts.digits), parts.exponent
    while digits and digits[-1] == 0 and exponent < 0:
        digits.pop()
        exponent += 1
    scale = max(-exponent, 0) if digits else 0
    # Native exact ranges, not a configurable precision policy:
    # NUMERIC is a signed 38-digit coefficient at scale9;
    # BIGNUMERIC is a signed 256-bit coefficient at scale38.
    numeric_max = Decimal((0, tuple(map(int, str(10**38 - 1))), -9))
    big_max = Decimal((0, tuple(map(int, str(2**255 - 1))), -38))
    big_min = Decimal((1, tuple(map(int, str(2**255))), -38))
    if scale <= 9 and value.copy_abs() <= numeric_max:
        return "NUMERIC"
    if scale <= 38 and big_min <= value <= big_max:
        return "BIGNUMERIC"
    return None


def _bq_exact_decimal_cast_sql(generator, expression: exp.Cast) -> str:
    """Preserve only intrinsic exact-literal casts; leave other casts alone."""
    target = expression.args.get("to")
    value = _intrinsic_exact_decimal_value(expression)
    if value is not None:
        native = bigquery_exact_decimal_type(value)
        if native is None:
            raise ExactDecimalUnavailable(
                "BigQuery cannot exactly represent the requested SQL decimal "
                "literal; a rounded comparison was not run."
            )
        exact = expression.copy()
        exact.set("to", exp.DataType.build(native, dialect="bigquery"))
        return generator.cast_sql(exact)
    # Removing DECIMAL(p, s) parameters from an authored CAST changes values
    # and overflow behavior relative to PostgreSQL. BigQuery's parameterized
    # cast is not a safe equivalent across PostgreSQL's precision/scale range;
    # refuse instead of silently emitting a wider NUMERIC cast.
    target_name = str(getattr(target.this, "value", target.this)).upper() if target is not None else ""
    if target is not None and target.expressions and target_name in {
        "DECIMAL", "NUMERIC", "DEC", "NUMBER", "BIGNUMERIC", "BIGDECIMAL",
    }:
        if _LITERAL_PROBE_DECIMAL.get():
            try:
                precision, scale = (int(param.name) for param in target.expressions)
            except (TypeError, ValueError):
                pass
            else:
                big_requested = target_name in {"BIGNUMERIC", "BIGDECIMAL"}
                numeric_fits = (
                    1 <= precision <= 38 and 0 <= scale <= min(9, precision)
                    and precision - scale <= 29
                )
                big_fits = (
                    1 <= precision <= 76 and 0 <= scale <= min(38, precision)
                    and precision - scale <= 38
                )
                native = (
                    "NUMERIC" if numeric_fits and not big_requested
                    else "BIGNUMERIC" if big_fits
                    else None
                )
                if native is not None:
                    # BigQuery drops column type parameters in expressions. The
                    # fixed probe literals fit their declared precision/scale;
                    # preserve the native exact kind, which governs arithmetic.
                    exact = expression.copy()
                    exact.set("to", exp.DataType.build(native, dialect="bigquery"))
                    return generator.cast_sql(exact)
            raise ExactDecimalUnavailable(
                "BigQuery cannot represent this literal probe's decimal type exactly."
            )
        raise ExactDecimalUnavailable(
            "BigQuery cannot preserve PostgreSQL precision/scale semantics for "
            "this authored decimal cast; the query was not translated."
        )
    # Keep existing normalization for harmless length/precision-only types.
    ordinary = expression.copy()
    if target is not None:
        ordinary.set("to", transforms.remove_precision_parameterized_types(target.copy()))
    return generator.cast_sql(ordinary)


# Bug-982 fail-closed backstop. EXACT is the default accuracy mode (spec I9:
# absent policy means exact). The BigQuery generator transform
# ``_bq_within_group_sql`` therefore REFUSES to emit an approximate
# ``APPROX_QUANTILES`` for a percentile ordered-set aggregate unless approximate
# mode is EXPLICITLY entered via ``bigquery_approx_quantiles()``. Without this,
# any percentile ``WITHIN GROUP`` reaching ANY ``.sql(dialect="bigquery")`` call
# (the raw/passthrough/no-columns/derived-expression source paths, not only the
# ``_build_source_sql`` boundary that runs the exact statement rewrite) would
# silently return an approximate value — the exact wrong-number class Bug-982
# closes. In exact mode such a node raises :class:`ExactQuantileUnavailable`
# (fail closed), closing the silent-approximation class on EVERY BigQuery
# generation path.
#
# Error VISIBILITY differs by path. On the ``_build_source_sql`` boundary the
# raise propagates as the typed ``ExactQuantileUnavailable`` the caller can route
# on. On the raw/passthrough sibling paths the raise is CAUGHT by the broad
# ``except Exception`` fallbacks in ``dialects.py`` (``_transpile_to_dialect`` /
# ``_translate_raw_sql`` / ``_requote_identifiers_for_bigquery``): those return
# the un-transpiled PG SQL, which then fails LOUD at BigQuery (a source syntax
# error) rather than returning a wrong number. Threading the typed code through
# those wrappers touches out-of-scope ``dialects.py`` and is deferred (see the
# Bug-982 registry note); the safety-critical invariant — never a silent
# approximate — holds on all paths.
import contextlib as _contextlib
from contextvars import ContextVar as _ContextVar

# Task-scoped (NOT thread-local): the query-router is an asyncio service, so a
# thread-local would leak the accuracy mode across concurrent tasks that share
# the event-loop thread (a caller holding approx mode across an ``await`` would
# make a concurrent EXACT request silently approximate — the Bug-982 wrong-number
# class). A ``ContextVar`` is copied per asyncio Task, so each request keeps its
# own accuracy mode.
_APPROX_ENABLED: _ContextVar[bool] = _ContextVar(
    "bq_approx_quantiles_enabled", default=False
)


def _approx_quantiles_enabled() -> bool:
    return _APPROX_ENABLED.get()


@_contextlib.contextmanager
def bigquery_approx_quantiles():
    """Enter APPROXIMATE quantile mode for BigQuery percentile rendering.

    Inside this context the BigQuery generator transform emits
    ``APPROX_QUANTILES`` for a percentile ordered-set aggregate; outside it (the
    default EXACT mode) an un-rewritten percentile ``WITHIN GROUP`` reaching the
    BigQuery generator raises :class:`ExactQuantileUnavailable`.

    Task-scoped via a ``ContextVar`` so concurrent asyncio requests do not leak
    each other's accuracy mode. Callers opt into approximation explicitly per the
    accuracy policy (spec I9).
    """
    token = _APPROX_ENABLED.set(True)
    try:
        yield
    finally:
        _APPROX_ENABLED.reset(token)


def redshift_text_bytes(value: exp.Expression) -> exp.Expression:
    """Compare UTF-8 bytes so VARCHAR trailing blanks remain significant."""
    return exp.Anonymous(this="TO_VARBYTE", expressions=[value, exp.Literal.string("utf8")])


def group_constant_keys_once(query: exp.Select) -> None:
    """Replace a GROUP BY whose keys are all constant by ``HAVING COUNT(*) > 0``,
    combined with any HAVING by AND: one group for any rows, none for no rows."""
    query.args["group"].pop()
    query.having(exp.GT(this=exp.Count(this=exp.Star()), expression=exp.Literal.number(0)), copy=False)


def group_uses_output_alias(
    column: exp.Column, name: str, group: exp.Group | None, aliases, inputs,
) -> bool:
    """PostgreSQL resolves a standalone grouping name against inputs first."""
    return bool(not column.table and group is not None
                and any(item.unnest() is column for item in group.expressions)
                and name in aliases and name not in inputs)


def _bq_splitpart_sql(
    self: _BigQueryDialect.Generator, expression: exp.SplitPart
) -> str:
    """Use safe indexing for short rows and count negative positions from the end."""
    value = self.sql(expression, "this")
    delimiter = postgres_text_literal(expression.args["delimiter"].unnest())
    if isinstance(delimiter, exp.Cast) and delimiter.to.is_type("text"):
        delimiter = delimiter.this.unnest()
    idx = expression.args["part_index"]
    position = self.sql(idx)
    if any(isinstance(arg, exp.Null) for arg in (expression.this, delimiter, idx)):
        return "CAST(NULL AS STRING)"
    if not isinstance(delimiter, exp.Literal) or not delimiter.is_string:
        from sqlglot.errors import UnsupportedError

        raise UnsupportedError("BigQuery SPLIT_PART requires a literal delimiter.")
    # BigQuery splits on character boundaries for ''. PostgreSQL treats
    # the entire value as one field, accessible from either end.
    if delimiter.this == "":
        field = f"IF(({position}) IN (1, -1), {value}, '')"
    else:
        parts = f"SPLIT({value}, {self.sql(delimiter)})"
        if isinstance(idx, exp.Literal) and idx.is_int and int(idx.this) > 0:
            offset = str(int(idx.this) - 1)
        else:
            offset = f"IF(({position}) < 0, ARRAY_LENGTH({parts}) + ({position}), ({position}) - 1)"
        field = f"COALESCE({parts}[SAFE_OFFSET({offset})], '')"
    return (
        f"CASE WHEN ({value}) IS NULL OR ({position}) IS NULL THEN NULL "
        f"WHEN ({position}) = 0 THEN ERROR('SPLIT_PART position cannot be zero') ELSE {field} END"
    )


# ---------------------------------------------------------------------------
# Bug-982 EXACT-mode analytic rewrite
# ---------------------------------------------------------------------------

# Percentile ordered-set aggregate node types handled by the exact rewrite.
_PERCENTILE_NODES = (exp.PercentileCont, exp.PercentileDisc)


def _percentile_within_group(node: exp.Expression) -> bool:
    return isinstance(node, exp.WithinGroup) and isinstance(
        node.this, _PERCENTILE_NODES
    )


def _ordered_column(within_group: exp.WithinGroup) -> exp.Ordered | None:
    """Return the single ``Ordered`` node of a percentile WITHIN GROUP, or None
    when the ordered column cannot be uniquely identified (unsupported shape)."""
    order = within_group.args.get("expression")
    if not isinstance(order, exp.Order):
        return None
    exprs = order.expressions
    if len(exprs) != 1:
        return None
    ordered = exprs[0]
    if isinstance(ordered, exp.Ordered):
        return ordered
    # Bare column with no explicit direction: wrap so callers see one shape.
    return exp.Ordered(this=ordered)


def _literal_fraction(percentile: exp.Expression) -> Decimal | None:
    """Exact ``Decimal`` fraction of a percentile node, or None if not a
    numeric literal (parameterised fractions cannot be rendered as an exact
    analytic call with a constant fraction)."""
    frac = percentile.this
    if isinstance(frac, exp.Literal) and not frac.is_string:
        try:
            return Decimal(str(frac.this))
        except (TypeError, ValueError, ArithmeticError):
            return None
    return None


def _has_column_free_function(node: exp.Expression) -> bool:
    """True when *node* contains a FUNCTION call that takes NO column argument.

    A column-free function is the structural signature of a volatile /
    session-state / non-deterministic value: ``CURRENT_TIMESTAMP``,
    ``UTC_TIMESTAMP()``, ``LOCALTIMESTAMP``, ``SESSION_USER``, ``RANDOM()``,
    ``RANDSTR(10, 1)``, ``UUID()``, ``NEXTVAL('seq')`` and every dialect synonym
    are ``exp.Func`` subclasses (or ``exp.Anonymous``) whose argument subtree
    contains no ``exp.Column``. This is a NAME-INDEPENDENT test, so it closes the
    whole volatile class permanently — the earlier hand-maintained volatile-name
    list was inherently incomplete against sqlglot's evolving node taxonomy
    (LOCALTIMESTAMP/UTC_TIMESTAMP/RANDSTR/SESSION_USER/CURRENT_SESSION each
    escaped it before being patched).

    A DETERMINISTIC function of a grouping key — ``UPPER(region)``,
    ``DATE_TRUNC('month', d)`` — is NOT column-free (its subtree references the
    grain column), so it is correctly treated as constant per partition. The
    only conservative over-rejection is a rare column-free DETERMINISTIC function
    (``CAST(1 AS BIGINT)``), which routes to source instead of being served —
    always correctness-safe, never a wrong number.
    """
    for sub in node.walk():
        if isinstance(sub, (exp.Func, exp.Anonymous)):
            if not any(isinstance(c, exp.Column) for c in sub.walk()):
                return True
    return False


def _is_constant_per_partition(
    projection: exp.Expression, grain_fingerprints: set[str]
) -> bool:
    """True when ``projection`` provably yields one value per partition (group).

    A projection is constant per partition when it equals a grain expression, or
    when it references only grain columns AND contains no column-free function
    call (the structural signature of a volatile/session value — see
    ``_has_column_free_function``), or when it is a pure literal/operator
    constant. A bare non-grain column, an expression over a non-grain column, or
    any volatile / non-deterministic function is NOT constant per partition —
    selecting it alongside the analytic percentile under ``SELECT DISTINCT``
    would return one row per distinct value (row multiplication / row-count
    divergence), not one row per group — so it fails closed to the typed error.
    """
    if projection.sql(dialect="postgres") in grain_fingerprints:
        return True
    if _has_column_free_function(projection):
        return False
    columns = list(projection.find_all(exp.Column))
    if not columns:
        # No columns and no column-free function — a pure literal/operator
        # constant (e.g. 1, 'x', 1 + 2).
        return True
    return all(c.sql(dialect="postgres") in grain_fingerprints for c in columns)


def _build_analytic_percentile(
    *,
    is_cont: bool,
    column: exp.Expression,
    fraction: Decimal,
    partition_by: list[exp.Expression],
) -> exp.Expression:
    """Build ``PERCENTILE_CONT|DISC(col, frac IGNORE NULLS) OVER (PARTITION BY …)``
    as a sqlglot AST node (rendered to BigQuery by the generator).

    Null policy is rendered EXPLICITLY as ``IGNORE NULLS`` (spec §5.8 reviewer
    note) — engine defaults differ and a silent ``RESPECT NULLS`` would change
    the population and the returned value.
    """
    percentile_cls = exp.PercentileCont if is_cont else exp.PercentileDisc
    percentile = percentile_cls(
        this=column.copy(),
        expression=exp.Literal.number(_format_fraction(fraction)),
    )
    ignore_nulls = exp.IgnoreNulls(this=percentile)
    window = exp.Window(this=ignore_nulls, over="OVER")
    if partition_by:
        window.set("partition_by", [p.copy() for p in partition_by])
    return window


def _format_fraction(fraction: Decimal) -> str:
    """Render a Decimal fraction without spurious exponent/trailing-zero noise
    so the emitted literal reads like the authored one (0.9, 0.5, 0.125)."""
    normalized = fraction.normalize()
    text = format(normalized, "f")
    return text


def rewrite_bigquery_exact_quantiles(tree: exp.Expression) -> exp.Expression:
    """EXACT-mode BigQuery quantile rewrite (Bug-982, spec §5.8 / Gap F).

    Rewrites a ``SELECT <grain>, PERCENTILE_CONT|DISC(p) WITHIN GROUP
    (ORDER BY col) … FROM … GROUP BY <grain>`` statement into the exact analytic
    form::

        SELECT DISTINCT <grain>,
               PERCENTILE_CONT|DISC(col, frac IGNORE NULLS)
                   OVER (PARTITION BY <grain>) AS <alias>
        FROM <filtered source>

    The ``GROUP BY`` is removed and the SELECT is marked ``DISTINCT`` to collapse
    the per-row analytic result to one row per group. The rewrite is applied to
    the (already filtered / joined) PostgreSQL-canonical statement; the caller
    transpiles the result to BigQuery so identifier quoting and syntax are
    produced by the generator (SQL Rule 1).

    Raises :class:`ExactQuantileUnavailable` when the statement shape cannot be
    rendered exactly (Phase-0 minimum core): the ``SELECT DISTINCT`` dedupe is
    only proven when every selected expression is constant per partition, so a
    statement that mixes the percentile with another aggregate at the same
    level, a percentile outside the top-level projection, a non-literal
    fraction, an unidentifiable ordered column, or a discrete DESC request
    (BigQuery's analytic ``PERCENTILE_DISC`` is ascending-only and has no
    data-independent ascending equivalent) is not achievable here.

    Only mutates ``Select`` statements that actually contain a percentile
    ordered-set aggregate; every other statement is returned unchanged.
    """
    percentile_groups = [
        n for n in tree.find_all(exp.WithinGroup) if _percentile_within_group(n)
    ]
    if not percentile_groups:
        return tree

    select = tree if isinstance(tree, exp.Select) else tree.find(exp.Select)
    if select is None:
        raise ExactQuantileUnavailable(
            "An exact percentile can only be rendered inside a SELECT statement "
            "for this source."
        )

    # Every percentile must be a top-level projection of THIS select. A
    # percentile nested in HAVING / a subquery / an arithmetic expression is not
    # covered by the Phase-0 minimum-core renderer.
    projections = list(select.expressions)
    projection_within_groups: list[exp.WithinGroup] = []
    for proj in projections:
        target = proj.this if isinstance(proj, exp.Alias) else proj
        if _percentile_within_group(target):
            projection_within_groups.append(target)

    if len(projection_within_groups) != len(percentile_groups):
        raise ExactQuantileUnavailable(
            "An exact percentile is only supported as a direct selected column "
            "for this source; it cannot appear inside HAVING, a subquery, or a "
            "compound expression here."
        )

    # Resolve the GROUP BY grain first — it is both the analytic PARTITION BY and
    # the reference set for the constant-per-partition proof below. ROLLUP / CUBE
    # / GROUPING SETS produce MULTIPLE grains (subtotal rows) that a single
    # PARTITION BY cannot express — reading only ``group.expressions`` would
    # silently emit a global (or wrong) partition and mislabel subtotal rows
    # (spec §5.4: grouping sets route to source). A non-column grain item
    # (ordinal literal, expression) likewise cannot be a trustworthy partition
    # key here. Both fail closed (Fable R1 finding 3).
    group = select.args.get("group")
    partition_by: list[exp.Expression] = []
    if isinstance(group, exp.Group):
        for _multi_key in ("rollup", "cube", "grouping_sets", "totals"):
            if group.args.get(_multi_key):
                raise ExactQuantileUnavailable(
                    "An exact percentile with ROLLUP/CUBE/GROUPING SETS cannot "
                    "be served for this source; each grouping set needs its own "
                    "proof."
                )
        for _grain_item in group.expressions:
            if isinstance(_grain_item, exp.Literal):
                raise ExactQuantileUnavailable(
                    "An exact percentile with a positional/literal GROUP BY key "
                    "cannot be served exactly for this source."
                )
        partition_by = list(group.expressions)

    # Canonical SQL text of each grain expression — the set of expressions that
    # are constant within a partition.
    grain_fingerprints = {g.sql(dialect="postgres") for g in partition_by}

    # After the GROUP BY is dropped and the SELECT is marked DISTINCT, dedupe is
    # only sound when EVERY non-percentile projection is CONSTANT PER PARTITION
    # (spec §5.8). A projection is constant per partition only when it is a
    # literal/constant or references solely grain expressions. Anything else — a
    # bare non-grain source column (row explosion under DISTINCT), another
    # aggregate (hybrid plan, deferred), or a window function that numbers source
    # rows — is not constant and fails closed with the typed error.
    for proj in projections:
        target = proj.this if isinstance(proj, exp.Alias) else proj
        if _percentile_within_group(target):
            continue
        if any(isinstance(n, exp.AggFunc) for n in target.walk()):
            raise ExactQuantileUnavailable(
                "An exact percentile cannot be combined with another aggregate "
                "in the same query for this source; request the percentile on "
                "its own or use a source that supports aggregate quantiles."
            )
        if any(isinstance(n, exp.Window) for n in target.walk()):
            raise ExactQuantileUnavailable(
                "An exact percentile cannot be combined with another window "
                "function in the same query for this source."
            )
        if not _is_constant_per_partition(target, grain_fingerprints):
            raise ExactQuantileUnavailable(
                "An exact percentile can only be selected alongside its grouping "
                "keys for this source; a non-grouped column would multiply the "
                "returned rows."
            )

    # Grain ⊆ projections: the projected tuple must UNIQUELY IDENTIFY each
    # partition, or ``SELECT DISTINCT`` merges distinct groups that happen to
    # share equal projected values — a silent row collapse (Fable R2 finding 1).
    # Aggregate GROUP BY semantics return one row per group EVEN WHEN a grain key
    # is not projected (duplicate labels allowed, spec §5.4); DISTINCT cannot
    # reproduce that when a grain key is missing from the projection. A grain key
    # bound only inside a complex expression (Bug-879: a CASE/COALESCE bucket
    # over the key) is likewise not a bare projected key, so groups sharing the
    # same bucket value and equal percentile collapse. Fail closed unless every
    # partition-by expression appears verbatim among the projected expressions.
    projection_fingerprints: set[str] = set()
    for proj in projections:
        target = proj.this if isinstance(proj, exp.Alias) else proj
        if _percentile_within_group(target):
            continue
        projection_fingerprints.add(target.sql(dialect="postgres"))
    missing_grain = grain_fingerprints - projection_fingerprints
    if missing_grain:
        raise ExactQuantileUnavailable(
            "An exact percentile for this source requires every grouping key to "
            "be selected so each group is returned exactly once; a grouping key "
            "is missing from the selected columns."
        )

    # HAVING / QUALIFY filter the aggregated groups. Dropping the GROUP BY to
    # emit the analytic form would orphan a HAVING (invalid BigQuery) and a
    # HAVING aggregate cannot be reproduced over the analytic rewrite — fail
    # closed rather than emit invalid or wrong SQL (Fable R1 finding 2).
    if select.args.get("having") is not None or select.args.get("qualify") is not None:
        raise ExactQuantileUnavailable(
            "An exact percentile with a HAVING/QUALIFY filter cannot be served "
            "for this source; the group filter cannot be reproduced over the "
            "analytic rewrite."
        )

    # An ORDER BY that references an aggregate is likewise not constant per
    # partition after the GROUP BY is dropped.
    order = select.args.get("order")
    if isinstance(order, exp.Order):
        if any(isinstance(n, exp.AggFunc) for n in order.walk()):
            raise ExactQuantileUnavailable(
                "An exact percentile with an aggregate in ORDER BY cannot be "
                "served for this source."
            )

    # Build the replacement analytic node for each percentile projection.
    for within_group in projection_within_groups:
        percentile = within_group.this
        is_cont = isinstance(percentile, exp.PercentileCont)

        ordered = _ordered_column(within_group)
        if ordered is None:
            raise ExactQuantileUnavailable(
                "The percentile's ordered column could not be identified for an "
                "exact rewrite on this source."
            )
        column = ordered.this
        is_desc = bool(ordered.args.get("desc"))

        fraction = _literal_fraction(percentile)
        if fraction is None:
            raise ExactQuantileUnavailable(
                "An exact percentile requires a literal fraction for this "
                "source; a parameterised or computed fraction cannot be served "
                "exactly."
            )

        if is_desc:
            if is_cont:
                # Continuous interpolation is positionally symmetric:
                # CONT(p) DESC == CONT(1 - p) ASC for every multiset.
                fraction = Decimal(1) - fraction
            else:
                # Discrete selects the value at a rank in the authored
                # direction; BigQuery's analytic PERCENTILE_DISC is
                # ascending-only and no ascending fraction reproduces a DESC
                # rank for all n (spec §4.1). Fail closed.
                raise ExactQuantileUnavailable(
                    "A discrete percentile in descending order cannot be served "
                    "exactly on this source; build the requested direction or "
                    "use an exact-capable source."
                )

        analytic = _build_analytic_percentile(
            is_cont=is_cont,
            column=column,
            fraction=fraction,
            partition_by=partition_by,
        )
        within_group.replace(analytic)

    # Collapse the per-row analytic to one row per group and drop the GROUP BY.
    select.set("distinct", exp.Distinct())
    select.set("group", None)

    # Bug-7841: grainless (no GROUP BY / no PARTITION BY) percentile over an
    # EMPTY input returns 0 rows from the analytic SELECT DISTINCT ... OVER ().
    # The PostgreSQL-canonical ordered-set aggregate (PERCENTILE_CONT(p) WITHIN
    # GROUP (ORDER BY col) with no GROUP BY) returns exactly ONE row with a NULL
    # value for empty input.  Wrap the grainless rewrite in an outer one-row
    # aggregate so the cardinality invariant holds.
    #
    # Codex gate finding A: MIN-wrap ONLY the analytic/percentile columns.
    # Constant/literal (non-analytic) projections must be emitted DIRECTLY
    # (un-wrapped) in the outer SELECT -- a bare constant in an aggregate-
    # no-GROUP-BY query returns exactly one row with the correct literal value.
    # MIN(constant) over 0 rows returns NULL, silently nulling the constant on
    # empty input, which diverges from PG semantics (constants survive an empty
    # aggregate group).
    if not partition_by:
        # Regression 2: when the percentile SELECT is a branch of a set
        # operation (UNION/INTERSECT/EXCEPT), `select is not tree`.  Splicing
        # the wrapped subtree back reliably is fragile; fail closed instead
        # of silently dropping the other branches.
        if select is not tree:
            raise ExactQuantileUnavailable(
                "A grainless percentile inside a set operation "
                "(UNION/INTERSECT/EXCEPT) cannot be served exactly for "
                "this source."
            )

        inner_select = select.copy()

        # Regression 1: hoist LIMIT/OFFSET/ORDER off the inner copy so they
        # apply AFTER the outer aggregate (PG semantics: aggregate first,
        # then limit/offset).  Without this, LIMIT 0 inside the subquery
        # empties it and the outer aggregate manufactures a spurious NULL row.
        hoisted_limit = inner_select.args.pop("limit", None)
        hoisted_offset = inner_select.args.pop("offset", None)
        hoisted_order = inner_select.args.pop("order", None)

        outer_projections = []
        for idx, proj in enumerate(inner_select.expressions):
            inner_expr = proj.this if isinstance(proj, exp.Alias) else proj

            # Regression 3: explicit fail-closed for SELECT * alongside a
            # percentile in the grainless case.  Star has no column and
            # would render as `* AS _q0` (invalid SQL).
            if isinstance(inner_expr, exp.Star):
                raise ExactQuantileUnavailable(
                    "A grainless percentile with SELECT * cannot be served "
                    "exactly for this source."
                )
            if isinstance(inner_expr, exp.Column) and isinstance(
                inner_expr.this, exp.Star
            ):
                raise ExactQuantileUnavailable(
                    "A grainless percentile with a qualified SELECT * "
                    "cannot be served exactly for this source."
                )

            is_analytic = any(isinstance(n, exp.Window) for n in inner_expr.walk())

            if isinstance(proj, exp.Alias):
                alias_name = proj.alias
            else:
                alias_name = f"_q{idx}"
                aliased = exp.Alias(
                    this=proj.copy(), alias=exp.to_identifier(alias_name),
                )
                inner_select.expressions[idx] = aliased

            if is_analytic:
                outer_projections.append(
                    exp.Alias(
                        this=exp.Min(this=exp.Column(this=exp.to_identifier(alias_name))),
                        alias=exp.to_identifier(alias_name),
                    )
                )
            else:
                # Constant/literal: emit directly so its value survives
                # empty input.  Invariant: every non-percentile projection
                # was validated constant by _is_constant_per_partition.
                outer_projections.append(
                    exp.Alias(
                        this=inner_expr.copy(),
                        alias=exp.to_identifier(alias_name),
                    )
                )

        outer = exp.Select().from_(
            exp.Subquery(this=inner_select, alias=exp.to_identifier("_sub"))
        )
        for op in outer_projections:
            outer = outer.select(op, copy=False)

        # Hoist limit/offset/order onto the outer select.
        if hoisted_order is not None:
            outer.set("order", hoisted_order)
        if hoisted_offset is not None:
            outer.set("offset", hoisted_offset)
            if hoisted_limit is None:
                # BigQuery requires LIMIT with OFFSET. The outer aggregate
                # produces one row, so LIMIT 1 preserves the requested page.
                hoisted_limit = exp.Limit(expression=exp.Literal.number(1))
        if hoisted_limit is not None:
            outer.set("limit", hoisted_limit)

        return outer

    return tree


def _bq_within_group_sql(
    self: _BigQueryDialect.Generator, expression: exp.WithinGroup
) -> str:
    """APPROX-mode BigQuery rendering of ``PERCENTILE_CONT/DISC(p) WITHIN GROUP
    (ORDER BY col)`` -> ``APPROX_QUANTILES(col, 100)[OFFSET(ROUND(p * 100))]``.

    This is the APPROXIMATE renderer, reachable only when the caller has
    explicitly opted into approximate mode. In EXACT mode (the default) the
    whole-statement :func:`rewrite_bigquery_exact_quantiles` consumes the
    percentile WITHIN GROUP nodes before generation, so this transform never
    sees a percentile node on the exact path.

    BigQuery's ``PERCENTILE_CONT`` / ``PERCENTILE_DISC`` are analytic-only (they
    require an ``OVER()`` clause) and are invalid inside a GROUP BY aggregate
    query, so the ordered-set ``WITHIN GROUP`` form errors on real BigQuery.
    ``APPROX_QUANTILES(col, N)`` returns the N+1 ascending quantile boundaries;
    the requested percentile is the boundary at ``ROUND(p * 100)``.

    ORDER direction: ``APPROX_QUANTILES`` always sorts ASCENDING, so a
    ``WITHIN GROUP (ORDER BY col DESC)`` maps to the ascending boundary at
    ``100 - ROUND(p * 100)``.

    Rounding: BigQuery's ``ROUND`` is half-up; a folded literal offset uses
    Decimal ``ROUND_HALF_UP`` to match.

    Falls through to the default ``WITHIN GROUP`` rendering for any non-
    percentile aggregate (e.g. ``STRING_AGG ... WITHIN GROUP``).
    """
    inner = expression.this
    if not isinstance(inner, _PERCENTILE_NODES):
        return self.withingroup_sql(expression)

    # Bug-982 fail-closed backstop: in EXACT mode (the default) a percentile
    # ordered-set aggregate must NOT be approximated. The exact analytic rewrite
    # (rewrite_bigquery_exact_quantiles) consumes these nodes before generation
    # on the certified source path; if one reaches the generator here in exact
    # mode it came from an un-rewritten sibling path (raw/passthrough/no-columns/
    # derived expression), so refuse rather than silently return an approximate
    # value. Approximate mode is entered explicitly via bigquery_approx_quantiles().
    if not _approx_quantiles_enabled():
        raise ExactQuantileUnavailable(
            "An exact percentile against this source cannot be rendered for this "
            "query shape; it is not eligible for the exact analytic rewrite and "
            "approximate mode was not requested."
        )

    fraction_node = inner.this
    order = expression.args.get("expression")
    ordered = None
    if isinstance(order, exp.Order):
        exprs = order.expressions
        if exprs:
            ordered = exprs[0]
    if ordered is None:
        # Cannot identify the ordered column — defer to default rendering.
        return self.withingroup_sql(expression)

    is_desc = bool(isinstance(ordered, exp.Ordered) and ordered.args.get("desc"))
    col_node = ordered.this if isinstance(ordered, exp.Ordered) else ordered
    col_sql = self.sql(col_node)

    # Resolve the OFFSET index. ASCENDING => ROUND(p * 100); DESCENDING =>
    # 100 - ROUND(p * 100) (APPROX_QUANTILES always sorts ascending).
    if isinstance(fraction_node, exp.Literal) and not fraction_node.is_string:
        try:
            idx = int(
                (Decimal(str(fraction_node.this)) * 100).quantize(
                    Decimal("1"), rounding=ROUND_HALF_UP
                )
            )
            offset = str(100 - idx if is_desc else idx)
        except (TypeError, ValueError, ArithmeticError):
            offset = _bq_round_offset_expr(self.sql(fraction_node), is_desc)
    else:
        offset = _bq_round_offset_expr(self.sql(fraction_node), is_desc)

    return f"APPROX_QUANTILES({col_sql}, 100)[OFFSET({offset})]"


def _bq_round_offset_expr(fraction_sql: str, is_desc: bool) -> str:
    """Runtime OFFSET expression for a non-literal percentile fraction:
    ``ROUND(p * 100)`` ascending, ``100 - ROUND(p * 100)`` descending."""
    rounded = f"CAST(ROUND({fraction_sql} * 100) AS INT64)"
    return f"100 - {rounded}" if is_desc else rounded


# The ISO week date part of each target whose plain WEEK is not the ISO week.
# PostgreSQL-canonical ``EXTRACT(WEEK FROM d)`` is the ISO-8601 week number
# (Monday start, 1..53). BigQuery WEEK is Sunday-based (0..53) and SQL Server
# WEEK follows DATEFIRST; their ISO parts are ISOWEEK and ISO_WEEK.
_ISO_WEEK_PART = {"bigquery": "ISOWEEK", "tsql": "ISO_WEEK", "snowflake": "WEEKISO"}

def rewrite_week_to_iso_week(tree: exp.Expression, target_dialect: str) -> exp.Expression:
    """Render PostgreSQL-canonical ISO week/year/weekday parts exactly.

    BigQuery/SQL Server/Snowflake use their ISO week part. Snowflake names
    ISO year/weekday explicitly; SQL Server uses day differences and its ISO
    week number to stay independent of DATEFIRST. BigQuery week truncation
    stays Monday-based. Spark names its ISO year explicitly, and Redshift
    derives ISO year/weekday from its ISO week and Sunday-zero weekday.
    Call only on PostgreSQL-canonical SQL: target-authored
    WEEK is the author's own choice. The query router, KPI compiler and
    time-variant emitter share this transform.
    """
    if target_dialect not in {"bigquery", "tsql", "snowflake", "spark", "redshift"}:
        return tree
    iso_part = _ISO_WEEK_PART.get(target_dialect, "WEEK")
    datetime_trunc = getattr(exp, "DatetimeTrunc", None)
    trunc_types = (exp.TimestampTrunc, exp.DateTrunc) + (
        (datetime_trunc,) if datetime_trunc is not None else ()
    )

    def _part(unit_node) -> str:
        return str(unit_node.this or "").upper() if isinstance(unit_node, (exp.Var, exp.Literal)) else ""

    def _tsql_iso_weekday(value: exp.Expression) -> exp.Expression:
        # 1900-01-01 was Monday. Day differences do not depend on DATEFIRST;
        # normalize the remainder twice so pre-1900 dates work as well.
        days = exp.DateDiff(
            this=exp.cast(value.copy(), "DATE"),
            expression=exp.cast(exp.Literal.string("1900-01-01"), "DATE"),
            unit=exp.Var(this="DAY"),
        )
        remainder = exp.Mod(this=days, expression=exp.Literal.number(7))
        positive = exp.Paren(this=exp.Add(this=remainder, expression=exp.Literal.number(7)))
        return exp.Paren(this=exp.Add(
            this=exp.Mod(this=positive, expression=exp.Literal.number(7)),
            expression=exp.Literal.number(1),
        ))

    def _transform(node):
        if target_dialect == "tsql" and isinstance(node, exp.DateSub):
            # SQLGlot's T-SQL generator has no DateSub transform. Keep the
            # canonical date operation and lower it through native DATEADD.
            return exp.DateAdd(
                this=node.this.copy(), expression=exp.Neg(this=node.expression.copy()),
                unit=node.args["unit"].copy(),
            )
        if isinstance(node, trunc_types):
            unit_node = node.args.get("unit")
            if _part(unit_node) == "WEEK":
                if target_dialect == "bigquery":
                    node = node.copy()
                    node.set("unit", exp.Var(this=iso_part))
                    return node
                if target_dialect == "snowflake":
                    operand = node.this.copy()
                    return exp.DateAdd(
                        this=exp.DateTrunc(
                            unit=exp.Literal.string("DAY"),
                            this=operand.copy(),
                        ),
                        expression=exp.Sub(
                            this=exp.Literal.number(1),
                            expression=exp.Anonymous(
                                this="DAYOFWEEKISO",
                                expressions=[operand.copy()],
                            ),
                        ),
                        unit=exp.Var(this="DAY"),
                    )
                if target_dialect == "tsql":
                    return exp.DateAdd(
                        this=exp.TimestampTrunc(unit=exp.Var(this="DAY"), this=node.this.copy()),
                        expression=exp.Sub(this=exp.Literal.number(1), expression=_tsql_iso_weekday(node.this)),
                        unit=exp.Var(this="DAY"),
                    )
            return node
        if isinstance(node, exp.Extract):
            part = _part(node.this)
            if target_dialect == "redshift" and part in {"ISOYEAR", "ISODOW"}:
                operand = node.expression
                if part == "ISODOW":
                    weekday = exp.Extract(this=exp.Var(this="DOW"), expression=operand.copy())
                    return exp.Case().when(
                        exp.EQ(this=weekday.copy(), expression=exp.Literal.number(0)),
                        exp.Literal.number(7),
                    ).else_(weekday)
                shifted = exp.DateAdd(
                    this=operand.copy(),
                    expression=exp.Sub(
                        this=exp.Literal.number(26),
                        expression=exp.Extract(this=exp.Var(this="WEEK"), expression=operand.copy()),
                    ),
                    unit=exp.Var(this="DAY"),
                )
                return exp.Extract(this=exp.Var(this="YEAR"), expression=shifted)
            if target_dialect == "tsql" and part == "DOY":
                node = node.copy()
                node.set("this", exp.Var(this="DAYOFYEAR"))
                return node
            if target_dialect == "tsql" and part in {"ISOYEAR", "ISODOW", "DOW"}:
                weekday = _tsql_iso_weekday(node.expression)
                if part == "ISODOW":
                    return weekday
                if part == "DOW":
                    return exp.Paren(this=exp.Mod(this=weekday, expression=exp.Literal.number(7)))
                # Shift into the ISO year's interior using its native week.
                year_anchor = exp.DateAdd(
                    this=node.expression.copy(),
                    expression=exp.Sub(
                        this=exp.Literal.number(26),
                        expression=exp.Extract(
                            this=exp.Var(this="ISO_WEEK"), expression=node.expression.copy(),
                        ),
                    ),
                    unit=exp.Var(this="DAY"),
                )
                return exp.Extract(this=exp.Var(this="YEAR"), expression=year_anchor)
            if target_dialect in {"bigquery", "spark"} and part in {"DOW", "ISODOW"}:
                weekday = exp.Extract(this=exp.Var(this="DAYOFWEEK"), expression=node.expression.copy())
                if part == "DOW":
                    return exp.Paren(this=exp.Sub(this=weekday, expression=exp.Literal.number(1)))
                return exp.Paren(this=exp.Add(
                    this=exp.Mod(
                        this=exp.Paren(this=exp.Add(this=weekday, expression=exp.Literal.number(5))),
                        expression=exp.Literal.number(7),
                    ),
                    expression=exp.Literal.number(1),
                ))
            if target_dialect == "snowflake" and part in {"DOW", "ISODOW"}:
                weekday = exp.Anonymous(this="DAYOFWEEKISO", expressions=[node.expression.copy()])
                return (exp.Paren(this=exp.Mod(this=weekday, expression=exp.Literal.number(7)))
                        if part == "DOW" else weekday)
            if target_dialect == "snowflake":
                part = {"ISOYEAR": "YEAROFWEEKISO", "ISODOW": "DAYOFWEEKISO"}.get(part, part)
            if target_dialect == "spark" and part == "ISOYEAR":
                part = "YEAROFWEEK"
            if part == "WEEK":
                part = iso_part
            if part != _part(node.this):
                node = node.copy()
                node.set("this", exp.Var(this=part))
        return node

    # Visit children first: an ISO-week operand can itself construct a date
    # from ISOYEAR (the prior-year week-53 boundary). Replacing its outer
    # Extract in a preorder transform would otherwise skip that inner part.
    result = tree.copy()
    for node in reversed(list(result.walk())):
        replacement = _transform(node)
        if node is result:
            result = replacement
        elif replacement is not node:
            node.replace(replacement)
    return result


def rewrite_bigquery_week_to_postgres(
    tree: exp.Expression, *, target_dialect: str = "postgres", schema=None,
) -> exp.Expression:
    """Translate BigQuery week/weekday constructs to PostgreSQL-canonical equivalents.

    BigQuery ``WEEK`` (and ``WEEK(SUNDAY)``) starts on Sunday and ``EXTRACT(WEEK
    FROM d)`` returns ``0..53`` (dates before the first Sunday of the year are
    in week ``0``), whereas PostgreSQL ``DATE_TRUNC('week', d)`` and
    ``EXTRACT(WEEK FROM d)`` use Monday-based ISO weeks (``1..53``). BigQuery
    ``ISOWEEK`` maps to PostgreSQL's ``WEEK``, and BigQuery ``DAYOFWEEK``
    (``1..7``, Sunday=1) maps to ``EXTRACT(DOW FROM d) + 1``.

    ``TIMESTAMP_TRUNC(ts, WEEK, zone)`` truncates on the wall clock of
    ``zone``: the instant is converted to local time, shifted and truncated
    there (so a DST change cannot move a row across a week), then converted
    back to an instant. Only PostgreSQL keeps those ``AT TIME ZONE`` steps
    exact, so another *target_dialect* refuses a zoned week truncation.

    All BigQuery truncation spellings preserve their operand's type. On
    PostgreSQL absolute timestamps truncate in their explicit zone or UTC;
    timezone-free datetimes keep their wall clock, and dates stay dates.
    """
    to_postgres = (target_dialect or "postgres").lower() in ("postgres", "postgresql")
    typed_extraction = to_postgres or target_dialect == "tsql"
    datetime_trunc = getattr(exp, "DatetimeTrunc", None)
    trunc_types = (exp.TimestampTrunc, exp.DateTrunc) + (
        (datetime_trunc,) if datetime_trunc is not None else ()
    )

    def _temporal_type(operand, operation, *, allow_time=False):
        # Rewrites may deliberately annotate a parenthesized expression with
        # its proven result type. Read that annotation before unwrapping it;
        # the rewritten child itself may have no inferable type.
        dtype = operand.type
        while isinstance(operand, exp.Paren):
            operand = operand.this
        if dtype is None:
            dtype = operand.type
        supported = {
            exp.DataType.Type.DATE, exp.DataType.Type.DATETIME,
            exp.DataType.Type.TIMESTAMP, exp.DataType.Type.TIMESTAMPTZ,
            exp.DataType.Type.TIMESTAMPNTZ, exp.DataType.Type.TIMESTAMPLTZ,
        }
        if allow_time:
            supported.add(exp.DataType.Type.TIME)
        if dtype is None or dtype.this not in supported:
            raise ValueError(
                f"Cannot translate BigQuery {operation} to {target_dialect}: "
                "the operand must have a declared DATE, DATETIME or TIMESTAMP"
                f"{' or TIME' if allow_time else ''} type."
            )
        return dtype.this

    def _local_timestamp(operand, zone):
        return exp.AtTimeZone(
            this=exp.Cast(this=operand.copy(), to=exp.DataType.build("TIMESTAMPTZ")),
            zone=zone.copy(),
        )

    def _calendar_operand(operand, part):
        if isinstance(operand, exp.AtTimeZone):
            if not to_postgres and operand.args["zone"] != exp.Literal.string("UTC"):
                raise ValueError(
                    "Unsupported BigQuery time-zone extraction for a "
                    f"{target_dialect} source: {operand.sql(dialect='bigquery')}"
                )
            if _temporal_type(operand.this, "EXTRACT") not in {
                exp.DataType.Type.TIMESTAMPTZ, exp.DataType.Type.TIMESTAMPLTZ,
            }:
                raise ValueError("BigQuery time-zone extraction requires a declared TIMESTAMP operand.")
            return _local_timestamp(operand.this, operand.args["zone"])
        dtype = _temporal_type(operand, "EXTRACT", allow_time=True)
        if dtype == exp.DataType.Type.TIME:
            if part not in {"HOUR", "MINUTE", "SECOND", "MILLISECOND", "MICROSECOND"}:
                raise ValueError(f"Cannot translate BigQuery EXTRACT: TIME does not support calendar part {part}.")
            result = operand.copy()
            result.type = exp.DataType(this=dtype)
            return result
        if dtype in {exp.DataType.Type.TIMESTAMPTZ, exp.DataType.Type.TIMESTAMPLTZ}:
            return _local_timestamp(operand, exp.Literal.string("UTC"))
        return operand.copy()

    def _part(unit_node) -> str:
        return (
            str(unit_node.this or "").upper()
            if isinstance(unit_node, (exp.Var, exp.Literal))
            else ""
        )

    def _resolve_week_unit(unit_node) -> str:
        if isinstance(unit_node, exp.WeekStart):
            weekday = _part(unit_node.this)
            if weekday == "SUNDAY":
                return "WEEK"
            if weekday == "MONDAY":
                return "ISOWEEK"
            raise ValueError(
                f"Unsupported BigQuery week start unit: {unit_node.sql(dialect='bigquery')}"
            )
        return _part(unit_node)

    def _transform(node):
        if isinstance(node, trunc_types):
            dtype = None
            if to_postgres:
                dtype = _temporal_type(node.this, node.sql_name())
                node = node.copy()
                if dtype in {exp.DataType.Type.TIMESTAMPTZ, exp.DataType.Type.TIMESTAMPLTZ}:
                    if node.args.get("zone") is None:
                        node.set("zone", exp.Literal.string("UTC"))
                elif node.args.get("zone") is not None:
                    raise ValueError("BigQuery time-zone truncation requires a declared TIMESTAMP operand.")
            truncated = _truncate(node)
            if dtype == exp.DataType.Type.DATE:
                truncated = exp.Cast(this=truncated, to=exp.DataType.build("DATE"))
            if dtype is not None:
                # Outer truncations/EXTRACT read the rewritten child's type;
                # a newly constructed SQLGlot node has no inferred type.
                truncated.type = exp.DataType(this=dtype)
            return truncated
        return _transform_other(node)

    def _truncate(node):
        unit_node = node.args.get("unit")
        part = _resolve_week_unit(unit_node)
        zone = node.args.get("zone")
        if zone is not None and part in ("WEEK", "ISOWEEK"):
            if not to_postgres:
                raise ValueError(
                    "Unsupported BigQuery time-zone week truncation for a "
                    f"{target_dialect} source: {node.sql(dialect='bigquery')}"
                )
            local = _local_timestamp(node.this, zone)
            if part == "WEEK":
                local_week = exp.DateSub(
                    this=exp.TimestampTrunc(
                        unit=exp.Var(this="WEEK"),
                        this=exp.DateAdd(this=exp.Paren(this=local), expression=exp.Literal.number(1),
                                         unit=exp.Var(this="DAY")),
                    ),
                    expression=exp.Literal.number(1), unit=exp.Var(this="DAY"),
                )
            else:
                local_week = exp.TimestampTrunc(unit=exp.Var(this="WEEK"), this=local)
            return exp.Paren(this=exp.AtTimeZone(this=exp.Paren(this=local_week), zone=zone.copy()))
        if part == "WEEK":
            return exp.Paren(this=exp.DateSub(
                this=exp.TimestampTrunc(
                    unit=exp.Var(this="WEEK"),
                    this=exp.DateAdd(this=node.this.copy(), expression=exp.Literal.number(1),
                                     unit=exp.Var(this="DAY")),
                ),
                expression=exp.Literal.number(1), unit=exp.Var(this="DAY"),
            ))
        if part == "ISOWEEK":
            part = "WEEK"
        if part:
            return exp.TimestampTrunc(unit=exp.Var(this=part), this=node.this.copy(),
                                      zone=zone.copy() if zone is not None else None)
        return node

    def _transform_other(node):
        if isinstance(node, exp.Extract):
            unit_node = node.this
            if isinstance(unit_node, exp.WeekStart):
                weekday = _part(unit_node.this)
                if weekday != "SUNDAY":
                    raise ValueError(
                        f"Unsupported BigQuery EXTRACT week start: {unit_node.sql(dialect='bigquery')}"
                    )
                part = "WEEK"
            else:
                part = _part(unit_node)
            if typed_extraction:
                node = node.copy()
                node.set("expression", _calendar_operand(node.expression, part))
                if part in {"HOUR", "MINUTE", "SECOND", "MILLISECOND", "MICROSECOND"}:
                    # BigQuery time components are integers for TIME, DATETIME
                    # and TIMESTAMP; PostgreSQL includes seconds in subseconds.
                    result = node
                    if to_postgres and part in {"SECOND", "MILLISECOND", "MICROSECOND"}:
                        if part != "SECOND":
                            result = exp.Mod(this=result, expression=exp.Literal.number(
                                1000 if part == "MILLISECOND" else 1000000,
                            ))
                        result = exp.Floor(this=result)
                    return exp.Cast(this=result, to=exp.DataType.build("BIGINT"))
            if part == "WEEK":
                operand = node.expression.copy()
                doy = exp.Extract(this=exp.Var(this="DOY"), expression=operand.copy())
                dow = exp.Extract(this=exp.Var(this="DOW"), expression=operand.copy())
                numerator = exp.Paren(
                    this=exp.Add(
                        this=exp.Sub(this=doy, expression=dow),
                        expression=exp.Literal.number(6),
                    )
                )
                return exp.Floor(
                    this=exp.Div(
                        this=numerator,
                        expression=exp.Literal.number(7),
                    )
                )
            if part == "ISOWEEK":
                node = node.copy()
                node.set("this", exp.Var(this="WEEK"))
                return node
            if part == "DAYOFYEAR":
                node = node.copy()
                node.set("this", exp.Var(this="DOY"))
                return node
            if part == "DAYOFWEEK":
                return exp.Paren(
                    this=exp.Add(
                        this=exp.Extract(
                            this=exp.Var(this="DOW"),
                            expression=node.expression.copy(),
                        ),
                        expression=exp.Literal.number(1),
                    )
                )
        return node

    result = tree.copy()
    if (to_postgres and any(result.find(cls) is not None for cls in trunc_types)) or (
        typed_extraction and result.find(exp.Extract) is not None
    ):
        from sqlglot.optimizer.annotate_types import annotate_types
        from sqlglot.optimizer.scope import Scope, traverse_scope
        from sqlglot.schema import ensure_schema

        # Schema types describe the PostgreSQL source, not the input SQL.
        typed_schema = ensure_schema(schema, dialect="postgres" if to_postgres else target_dialect)
        expression_schema = ensure_schema({}, dialect="bigquery")
        # BigQuery's input functions (TIMESTAMP_SECONDS, CURRENT_TIMESTAMP,
        # etc.) must be typed using BigQuery metadata even though a supplied
        # schema describes PostgreSQL physical columns. Annotate physical leaves
        # from the source schema first, then infer expression types with an empty
        # BigQuery schema so its dialect controls function semantics without
        # reinterpreting timezone-free PostgreSQL column types.
        scopes = list(traverse_scope(result))

        def _scope_outputs(scope):
            """Return ordered (name, proven dtype) outputs, or None if opaque."""
            query = scope.expression
            if isinstance(query, exp.SetOperation):
                arms = list(scope.union_scopes)
                if len(arms) < 2:
                    return None
                outputs = [_scope_outputs(arm) for arm in arms]
                if any(arm is None for arm in outputs):
                    return None
                width = len(outputs[0])
                if any(len(arm) != width for arm in outputs[1:]):
                    return None
                merged = []
                for index, (name, first_dtype) in enumerate(outputs[0]):
                    types = [arm[index][1] for arm in outputs]
                    # An explicit untyped NULL arm is nullable, not a
                    # conflicting type. Ignore NULL only when at least one
                    # non-NULL arm establishes a compatible concrete type;
                    # unknown expressions and incompatible concrete types
                    # remain unproven.
                    non_null = [dtype for dtype in types if dtype is not None
                                and dtype.this != exp.DataType.Type.NULL]
                    has_unknown = any(dtype is None
                                      or dtype.this == exp.DataType.Type.UNKNOWN
                                      for dtype in types)
                    same = (non_null and not has_unknown and all(
                        dtype.this == non_null[0].this for dtype in non_null
                    ))
                    merged.append((name, non_null[0].copy() if same else None))
                return merged
            if not isinstance(query, exp.Select):
                return None
            result = []
            for projection in query.expressions:
                if isinstance(projection, exp.Star) or (
                    isinstance(projection, exp.Column) and isinstance(projection.this, exp.Star)
                ):
                    star_table = projection.table if isinstance(projection, exp.Column) else None
                    sources = [
                        (node, src) for alias, (node, src) in scope.selected_sources.items()
                        if star_table is None or alias.lower() == star_table.lower()
                    ]
                    if not sources:
                        return None
                    for source_node, src in sources:
                        if isinstance(src, exp.Table):
                            columns = typed_schema.find(src, raise_on_missing=False)
                            if columns is None:
                                return None
                            for name in columns:
                                dtype = typed_schema.get_column_type(src, name)
                                result.append((name.lower(), dtype))
                        elif isinstance(src, Scope):
                            nested = _scope_outputs(src)
                            if nested is None:
                                return None
                            result.extend(nested)
                        else:
                            return None
                    continue
                name = projection.alias_or_name.lower()
                dtype = projection.type
                expression = projection.this if isinstance(projection, exp.Alias) else projection
                if isinstance(expression, exp.Null):
                    # SQLGlot represents an explicit NULL literal as an
                    # unknown type. Record it separately so UNION may merge
                    # it with a proven nullable arm without treating other
                    # unknown expressions as nullable.
                    dtype = exp.DataType(this=exp.DataType.Type.NULL)
                if ((dtype is None or dtype.this == exp.DataType.Type.UNKNOWN)
                        and isinstance(projection, exp.Alias)):
                    dtype = projection.this.type
                result.append((name, dtype if dtype is not None
                               and dtype.this != exp.DataType.Type.UNKNOWN else None))
            return result

        def _source_output_type(source_node, source, column_name):
            """Return a proven type and whether the source exposes this name."""
            if isinstance(source, Scope):
                outputs = _scope_outputs(source)
                if outputs is None:
                    return None, None
                alias = source_node.args.get("alias")
                renamed = [c.name.lower() for c in alias.columns] if alias is not None else []
                matches = [dtype for index, (name, dtype) in enumerate(outputs)
                           if (renamed[index] if index < len(renamed) else name) == column_name.lower()]
                if len(matches) != 1:
                    return None, bool(matches)
                dtype = matches[0]
                return (dtype if dtype is not None and dtype.this != exp.DataType.Type.UNKNOWN else None), True
            if isinstance(source, exp.Table):
                table_columns = typed_schema.find(source, raise_on_missing=False)
                if table_columns is None:
                    return None, None
                if typed_schema.has_column(source, column_name):
                    return typed_schema.get_column_type(source, column_name), True
                return None, False
            return None, None

        # First annotate physical leaves from the PostgreSQL source schema.
        # BigQuery's type annotator must not reinterpret a PostgreSQL
        # timezone-free TIMESTAMP as a BigQuery instant.
        for scope in scopes:
            sources = scope.selected_sources
            for column in scope.columns:
                if column.table:
                    selected = next((value for alias, value in sources.items()
                                     if alias.lower() == column.table.lower()), None)
                elif len(sources) == 1:
                    selected = next(iter(sources.values()))
                else:
                    selected = None
                if selected is not None and isinstance(selected[1], exp.Table):
                    dtype = typed_schema.get_column_type(selected[1], column)
                    if dtype is not None:
                        column.type = dtype

        annotate_types(result, schema=expression_schema, dialect="bigquery", overwrite_types=False)

        for scope in scopes:
            sources = scope.selected_sources
            unproven_columns = []
            for column in scope.columns:
                if column.table:
                    selected = next((value for alias, value in sources.items()
                                     if alias.lower() == column.table.lower()), None)
                    if selected is None:
                        continue
                    source_node, source = selected
                    if isinstance(source, exp.Table):
                        dtype = typed_schema.get_column_type(source, column)
                    else:
                        dtype, _ = _source_output_type(source_node, source, column.name)
                elif len(sources) == 1:
                    source_node, source = next(iter(sources.values()))
                    if isinstance(source, exp.Table):
                        dtype = typed_schema.get_column_type(source, column)
                    else:
                        dtype, _ = _source_output_type(source_node, source, column.name)
                else:
                    # Resolve an unqualified output only when the visible source
                    # schemas prove that exactly one source supplies it. An
                    # unknown source schema is a possible competing owner, so
                    # it keeps the type unknown and the existing strict guard
                    # continues to refuse the expression.
                    matches = []
                    unresolved_source = False
                    for source_node, source in sources.values():
                        candidate_type, present = _source_output_type(source_node, source, column.name)
                        if present is None:
                            unresolved_source = True
                        elif present:
                            matches.append(candidate_type)
                    dtype = (matches[0] if len(matches) == 1 and not unresolved_source
                             else None)
                if dtype is not None:
                    column.type = dtype.copy()
                elif (column.table and selected is not None and isinstance(source, Scope)) or (
                    not column.table and (len(sources) != 1 or isinstance(source, Scope))
                ):
                    unproven_columns.append(column)
            # Scopes are yielded from leaves outward. Refresh only this scope's
            # projections so outer derived scopes can consume proven types;
            # then clear unresolved references so SQLGlot cannot infer an
            # arbitrary type from the first side of an ambiguous name.
            annotate_types(scope.expression, schema=expression_schema,
                           dialect="bigquery", overwrite_types=False)
            for column in unproven_columns:
                column.type = exp.DataType(this=exp.DataType.Type.UNKNOWN)
    for node in reversed(list(result.walk())):
        replacement = _transform(node)
        if node is result:
            result = replacement
        elif replacement is not node:
            node.replace(replacement)
    return result


def _bq_column_named_like_its_table_sql(self, expression: exp.Column) -> str:
    """BigQuery reads a bare name equal to the table's name as the whole row.

    ``SELECT region FROM sales.region`` returns records there, so the column is
    written with its table. An ordering keeps a name the query itself returns.
    """
    if not expression.table:
        select = expression.find_ancestor(exp.Select)
        source = select and (select.args.get("from_") or select.args.get("from"))
        table = source and source.this
        name = expression.name.casefold()
        if (isinstance(table, exp.Table) and not table.alias and table.name.casefold() == name
                and not select.args.get("joins")):
            ordering = expression.find_ancestor(exp.Order, exp.Window, exp.Select)
            returned = isinstance(ordering, exp.Order) and ordering.parent is select and any(
                output.alias_or_name.casefold() == name for output in select.expressions
            )
            if not returned:
                expression = exp.column(expression.this.copy(), table=table.this.copy())
    return self.column_sql(expression)


def register_bigquery_patches() -> None:
    """Register all BigQuery dialect patches. Safe to call multiple times."""
    _BigQueryDialect.Generator.TRANSFORMS[exp.Column] = _bq_column_named_like_its_table_sql
    if exp.SplitPart not in _BigQueryDialect.Generator.TRANSFORMS:
        _BigQueryDialect.Generator.TRANSFORMS[exp.SplitPart] = _bq_splitpart_sql
    if exp.WithinGroup not in _BigQueryDialect.Generator.TRANSFORMS:
        _BigQueryDialect.Generator.TRANSFORMS[exp.WithinGroup] = _bq_within_group_sql
    _BigQueryDialect.Generator.TRANSFORMS[exp.Cast] = _bq_exact_decimal_cast_sql
    # sqlglot reads a backslash escape only when the quote it escapes is the
    # whole delimiter, so \' ended a '''...''' literal early and \" kept its
    # backslash in a '...' literal. Only the reading map changes: the generator
    # escapes the delimiter itself, and raw strings never use this map.
    _BigQueryDialect.UNESCAPED_SEQUENCES = {
        **_BigQueryDialect.UNESCAPED_SEQUENCES,
        "\\'": "'", '\\"': '"', "\\`": "`", "\\?": "?",
    }


# ---------------------------------------------------------------------------
# Bug-10539: PostgreSQL catalogue SQL -> SQLite (JDBC gateway catalogue).
# The extension lives in the sibling module ``shared.sqlglot_pg_catalogue``;
# it is registered here so the project's sqlglot extensions have one entry.
# These names are an intentional re-export (the gateway catalogue imports them
# from here), hence F401 (Bug-10271).
# ---------------------------------------------------------------------------
from shared.sqlglot_pg_catalogue import (  # noqa: E402, F401
    PgCataloguePostgres,
    PgCatalogueSQLite,
    SQLITE_NUMERIC_COLLATION,
    UntranslatableConstruct,
    cast_target_name as pg_cast_target_name,
    translate as translate_pg_catalogue_to_sqlite,
)

# ---------------------------------------------------------------------------
# Bug-11051: PostgreSQL time-of-query functions (CURRENT_TIME, LOCALTIME, ...)
# for each source. The corrections live in the sibling module
# ``shared.sqlglot_time_of_query`` and are registered when this module is
# imported, so every service that renders SQL through the project's sqlglot
# extensions has them.
# ---------------------------------------------------------------------------
from shared.sqlglot_time_of_query import (  # noqa: E402
    register_time_of_query_patches,
)

register_time_of_query_patches()

register_mathematical_patches()


def _postgres_collate(this: exp.Expression | None, expression: exp.Expression | None) -> exp.Collate:
    # A qualified name after COLLATE identifies a catalog object. Keep it
    # out of column binding while preserving its PostgreSQL spelling.
    if isinstance(expression, exp.Column) and len(expression.parts) > 1 and all(
        isinstance(part, exp.Identifier) for part in expression.parts
    ):
        expression = expression.to_dot()
    return exp.Collate(this=this, expression=expression)


_PostgresDialect.Parser.TERM = {**_PostgresDialect.Parser.TERM, TokenType.COLLATE: _postgres_collate}

# Canonical intermediate serialization must preserve the already-decoded value
# too. Real foreign byte literals retain SQLGlot's original byte rendering.
_PostgresDialect.Generator.TRANSFORMS = {
    **_PostgresDialect.Generator.TRANSFORMS, exp.ByteString: _postgres_text_sql,
}
