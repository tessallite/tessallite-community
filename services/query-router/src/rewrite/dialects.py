"""Dialect/connector support for the query rewriter.

Pure, self-contained helpers: dialect/connector name mapping, the BigQuery
generator patch, and the raw-SQL dialect translation / transpile boundary.
All SQL is built PostgreSQL-canonical and translated here at the return edge.

Extracted from query_rewriter.py (Phase 3 decomposition); behaviour-identical.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import re
from datetime import date, datetime, time
from typing import Iterator, Sequence

import sqlglot
from sqlglot import ErrorLevel, exp
from sqlglot.errors import UnsupportedError
from sqlglot.schema import Schema
from sqlglot.dialects.bigquery import BigQuery as _BigQueryDialect
from sqlglot.dialects.dialect import NormalizationStrategy

from src.ir.logical_query import SemanticBindingError, UnsupportedSQL
from shared.aggregate_type_mapping import source_numeric_kind
from shared.connector_qualify import CONNECTOR_TO_SQLGLOT_DIALECT
from shared.source_snapshot import SourceMoment, attach_historical_read_to_query

# Register missing sqlglot dialect generators (sqlglot 30.x gaps) on import.
from shared.sqlglot_compat import (
    ExactQuantileUnavailable,
    SingleStatementError,
    parse_single_statement,
    register_bigquery_patches,
    require_single_statement,
)

register_bigquery_patches()


@dataclass
class HistoricalReadRenderContext:
    """Request-local pre-render historical-read state for governed materialisation compiles."""

    moment: SourceMoment
    clause_by_dialect: dict[str, str] = field(default_factory=dict)
    use_dialect_fallback: bool = False
    source_types_by_id: dict[str, str] = field(default_factory=dict)
    applied: bool = False
    unpinnable: bool = False
    pinned_tables: list[tuple[str, ...]] = field(default_factory=list)

    def clause_kind_for(self, target_dialect: str) -> str:
        key = (target_dialect or "").lower()
        if key in self.clause_by_dialect:
            return self.clause_by_dialect[key]
        if self.use_dialect_fallback:
            from shared.semantic.materialization_plan import capabilities_of

            caps = capabilities_of(key)
            return caps.historical_read_clause if caps is not None else ""
        return ""

    def record_pinned(self, tables: Sequence[tuple[str, ...]]) -> None:
        existing = set(self.pinned_tables)
        for entry in tables:
            key = tuple(entry)
            if key not in existing:
                existing.add(key)
                self.pinned_tables.append(key)
        self.applied = True

    @property
    def is_applied(self) -> bool:
        return self.applied and not self.unpinnable and bool(self.pinned_tables)


_HISTORICAL_READ_CONTEXT: ContextVar[HistoricalReadRenderContext | None] = ContextVar(
    "tessallite_historical_read_render_context",
    default=None,
)


def current_historical_read_context() -> HistoricalReadRenderContext | None:
    return _HISTORICAL_READ_CONTEXT.get()


@contextmanager
def historical_read_render_scope(
    ctx: HistoricalReadRenderContext | None,
) -> Iterator[HistoricalReadRenderContext | None]:
    token = _HISTORICAL_READ_CONTEXT.set(ctx)
    try:
        yield ctx
    finally:
        _HISTORICAL_READ_CONTEXT.reset(token)


# Map sqlglot dialect strings → connector_qualify connector names.
_DIALECT_TO_CONNECTOR: dict[str, str] = {
    "bigquery": "bigquery",
    "spark": "hadoop_spark",
    "redshift": "redshift",
    "snowflake": "snowflake",
    "tsql": "sqlserver",
}


def _dialect_to_connector(dialect: str) -> str:
    """Convert a sqlglot dialect string to a connector_qualify connector name."""
    return _DIALECT_TO_CONNECTOR.get(dialect, "postgresql")


# Shared connector spellings plus legacy Spark names accepted by callers.
_CONNECTOR_TO_DIALECT: dict[str, str] = dict(CONNECTOR_TO_SQLGLOT_DIALECT)
# Aliases that may appear as connector names but are not in the canonical map.
_CONNECTOR_TO_DIALECT.setdefault("spark", "spark")
_CONNECTOR_TO_DIALECT.setdefault("spark_sql", "spark")


def _connector_to_dialect(connector: str) -> str:
    """Convert a connector_qualify connector name back to a sqlglot dialect."""
    return _CONNECTOR_TO_DIALECT.get((connector or "").lower(), "postgres")


def _dialect_from_connection_type(connector_type: str | None) -> str:
    """Map a normalized connection_type string to a sqlglot dialect name.

    Always call normalize_connection_type() before this function so that
    legacy aliases (e.g. ``jdbc`` → ``hadoop_spark``) are already collapsed.
    """
    return _connector_to_dialect(connector_type or "")


# Capabilities a caller asks of a dialect, instead of comparing dialect names.
# The dialect is a sqlglot dialect name; ``None`` is canonical PostgreSQL.
CANONICAL = "canonical"
"""SQL in this dialect is Tessallite's canonical PostgreSQL: it is read and
rendered as written, with no translation or pre-generation transform."""
AUTHORED_WEEK_REWRITE = "authored_week_rewrite"
"""Its ``WEEK`` means Sunday-start weeks. A statement written in it and run on
another dialect has its week parts rewritten, then renders as canonical SQL."""
NULL_SAFE_EQUALITY = "null_safe_equality"
"""It accepts ``IS NOT DISTINCT FROM`` (sqlglot's ``NullSafeEQ``)."""
AGGREGATE_OVERFLOW_FALLS_BACK = "aggregate_overflow_falls_back"
"""An arithmetic overflow while reading a stored aggregate on it is answered
from the source: re-averaging a stored SUM can exceed the widened AVG operand's
integral range where the source's own AVG still fits."""

# Capabilities only the listed dialects have.
_DIALECTS_WITH: dict[str, frozenset[str]] = {
    CANONICAL: frozenset({"postgres"}),
    AUTHORED_WEEK_REWRITE: frozenset({"bigquery"}),
    AGGREGATE_OVERFLOW_FALLS_BACK: frozenset({"redshift"}),
}
# Capabilities every dialect has except the listed ones. Redshift rejects
# ``IS NOT DISTINCT FROM`` although sqlglot 30.8 still renders it there
# (see ``shared/pocket/incremental.py``).
_DIALECTS_WITHOUT: dict[str, frozenset[str]] = {
    NULL_SAFE_EQUALITY: frozenset({"redshift"}),
}


def dialect_capability(dialect: str | None, capability: str) -> bool:
    """Whether *dialect* has *capability* (one of the constants above)."""
    name = (dialect or "postgres").lower()
    if name == "postgresql":
        name = "postgres"
    if capability in _DIALECTS_WITH:
        return name in _DIALECTS_WITH[capability]
    if capability in _DIALECTS_WITHOUT:
        return name not in _DIALECTS_WITHOUT[capability]
    raise ValueError(f"Unknown dialect capability {capability!r}")


def rounding_result_type(node: exp.Expression, dialect: str) -> exp.DataType:
    """Type a bound rounding expression using the source dialect's arithmetic."""
    if dialect == "redshift":
        from shared.redshift_numeric import numeric_type

        return numeric_type(node) or exp.DataType.build("UNKNOWN")

    operand = node.this
    kind = source_numeric_kind(operand.type.sql() if operand is not None and operand.type else None, dialect)
    if kind is None:
        return exp.DataType.build("UNKNOWN")
    if kind[0] == "float" or not isinstance(node, exp.Round):
        return operand.type
    decimals = node.args.get("decimals")
    if kind[0] == "exact":
        # ROUND keeps exact arithmetic rather than SQLGlot's generic DOUBLE.
        if not isinstance(decimals, exp.Literal):
            return operand.type
        try:
            scale = int(decimals.this)
            precision = int(operand.type.expressions[0].name)
            return exp.DataType.build(f"NUMERIC({precision}, {scale})", dialect=dialect)
        except (AttributeError, IndexError, TypeError, ValueError):
            return exp.DataType.build("NUMERIC", dialect=dialect)
    return operand.type if decimals is None else exp.DataType.build("NUMERIC", dialect=dialect)


def _is_constant_expression(node: exp.Expression) -> bool:
    """True for literals, NULL and booleans, also through brackets, casts,
    unary minus and arithmetic over constants. No function call counts, so a
    nondeterministic expression is never treated as constant."""
    if isinstance(node, (exp.Literal, exp.Boolean, exp.Null)):
        return True
    if isinstance(node, (exp.Paren, exp.Neg, exp.Cast)):
        return _is_constant_expression(node.this)
    if isinstance(node, (exp.Add, exp.Sub, exp.Mul, exp.Div)):
        return _is_constant_expression(node.left) and _is_constant_expression(node.right)
    return False


def null_order_key(value: exp.Expression, descending: bool) -> exp.Ordered:
    """The sort key that places empty values as PostgreSQL does, for a source
    that places them the other way round and takes no NULLS clause."""
    null_case = exp.Case(
        ifs=[exp.If(
            this=exp.Is(this=value.copy(), expression=exp.Null()),
            true=exp.Literal.number(1),
        )],
        default=exp.Literal.number(0),
    )
    # Explicit native null ordering prevents SQLGlot from adding another CASE
    # around this key.
    return exp.Ordered(this=null_case, desc=descending, nulls_first=not descending)


def _prepare_tsql_order_and_timestamps(tree: exp.Expression) -> exp.Expression:
    """Keep PostgreSQL sort and zoned-literal semantics in SQL Server's syntax."""
    for select in tree.find_all(exp.Select):
        limit = select.args.get("limit")
        if isinstance(limit, exp.Limit) and limit.expression == exp.Literal.number(0):
            # FETCH requires at least one row. TOP (0) is the same empty page
            # for every offset.
            select.set("offset", None)
        order = select.args.get("order")
        if order is None:
            continue
        distinct = select.args.get("distinct")
        distinct_on = distinct is not None and distinct.args.get("on") is not None
        projections = {
            item.alias: item.this
            for item in select.expressions if isinstance(item, exp.Alias)
        }
        ordered_items = []
        for item in order.expressions:
            key = item.this
            if not isinstance(key, exp.Column) or key.table or key.name not in projections:
                ordered_items.append(item)
                continue
            projected = projections[key.name]
            descending = bool(item.args.get("desc"))
            if distinct_on:
                # SQLGlot moves this ordering into ROW_NUMBER(), where an alias
                # binds to an input column: always order by the projected value.
                # A constant key cannot change the order and SQL Server refuses
                # constants in a window ORDER BY, so it is dropped.
                if not _is_constant_expression(projected):
                    item.set("this", projected.copy())
                    ordered_items.append(item)
                continue
            if _is_constant_expression(projected):
                # Its nullness is row-invariant. SQL Server refuses a constant
                # ORDER BY key, including a CASE over a constant projection.
                item.set("nulls_first", not descending)
                ordered_items.append(item)
                continue
            # SQLGlot lowers PostgreSQL NULL ordering to CASE WHEN key IS NULL.
            # T-SQL cannot resolve a SELECT alias inside that CASE, although a
            # bare ORDER BY alias is legal. Keep the alias as the value key:
            # replacing it with a literal makes ORDER BY positional, and an
            # unqualified input column can instead resolve to an output alias.
            if bool(item.args.get("nulls_first")) == descending:
                ordered_items.append(null_order_key(projected, descending))
                item.set("nulls_first", not descending)
            ordered_items.append(item)
        if not ordered_items:
            # Every authored key was a dropped constant: any row may represent
            # its DISTINCT ON group, and ROW_NUMBER() still needs an ordering.
            ordered_items.append(exp.Ordered(this=exp.Subquery(this=exp.select(exp.Null())), nulls_first=True))
        order.set("expressions", ordered_items)

    def normalize_zoned_literal(node: exp.Expression) -> exp.Expression:
        if not (isinstance(node, exp.Cast)
                and node.to.is_type(exp.DataType.Type.TIMESTAMPTZ)
                and isinstance(node.this, exp.Literal) and node.this.is_string):
            return node
        value = node.this.this
        match = re.fullmatch(
            r"(.*[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?)([+-])(\d{2})(\d{2})?", value,
        )
        if match:
            prefix, sign, hour, minute = match.groups()
            node.set("this", exp.Literal.string(f"{prefix}{sign}{hour}:{minute or '00'}"))
        return node

    return tree.transform(normalize_zoned_literal, copy=False)


def _is_is_not_null_on_agg_col(where_node: exp.Where, agg: exp.Expression) -> bool:
    """True when *where_node* is exactly ``WHERE <agg_col> IS NOT NULL``.

    The canonical semi-additive producer emits FILTER (WHERE col IS NOT NULL)
    which is semantically equivalent to IGNORE NULLS.  sqlglot parses
    ``IS NOT NULL`` as ``Not(Is(col, Null))``.

    Bug-7912: the prior code applied IGNORE NULLS unconditionally, dropping
    arbitrary predicates.  This helper structurally verifies the exact
    IS-NOT-NULL-on-the-aggregated-column shape so only the safe substitution
    fires.
    """
    cond = where_node.this
    if not isinstance(cond, exp.Not):
        return False
    is_node = cond.this
    if not isinstance(is_node, exp.Is):
        return False
    if not isinstance(is_node.expression, exp.Null):
        return False
    # The left-hand side of IS must reference the same column the aggregate
    # operates on.  For ARRAY_AGG(col ORDER BY ...) the value column is
    # nested: ArrayAgg.this may be an Order node whose .this is the column.
    # For ARRAY_AGG(DISTINCT col) the value is inside a Distinct node.
    agg_col = agg.this
    if isinstance(agg_col, exp.Order):
        agg_col = agg_col.this
    if isinstance(agg_col, exp.Distinct):
        _distinct_exprs = agg_col.expressions
        agg_col = _distinct_exprs[0] if _distinct_exprs else agg_col
    return is_node.this.sql() == agg_col.sql()


def _bq_filter_sql(self: _BigQueryDialect.Generator, expression: exp.Filter) -> str:
    """Translate only the FILTER shape equivalent to IGNORE NULLS."""
    agg = expression.this
    if isinstance(agg, exp.ArrayAgg) and _is_is_not_null_on_agg_col(expression.expression, agg):
        return self.sql(exp.IgnoreNulls(this=agg.copy()))

    # Wrapping the argument in IF and using IGNORE NULLS can drop accepted NULLs.
    self.unsupported("Aggregate FILTER is only supported for ARRAY_AGG filtered by its value IS NOT NULL.")
    return self.filter_sql(expression)


if exp.Filter not in _BigQueryDialect.Generator.TRANSFORMS:
    _BigQueryDialect.Generator.TRANSFORMS[exp.Filter] = _bq_filter_sql


def _bq_escape_sql(self: _BigQueryDialect.Generator, expression: exp.Escape) -> str:
    """Bug-7911: shape-guarded LIKE ESCAPE → BigQuery rewrite.

    ``LIKE ... ESCAPE '<char>'`` is valid ANSI/PG but NOT valid GoogleSQL.
    BigQuery uses backslash as the native (and only) LIKE escape character.

    When the escape char IS backslash: unwrap the Escape node — sqlglot
    already renders the backslash-escaped pattern correctly (Bug-6383).

    When the escape char is NOT backslash (Bug-7911): translate the pattern
    so that the custom escape char's semantics are preserved under BigQuery's
    native backslash escaping.  Translation:
      - ``<esc>%`` → ``\\%``  (literal percent)
      - ``<esc>_`` → ``\\_``  (literal underscore)
      - ``<esc><esc>`` → ``<esc>``  (literal escape char)
      - existing backslashes in the pattern are doubled (``\\`` → ``\\\\``)
        so they remain literal under BigQuery's backslash interpretation.
    A custom escape requires a string literal pattern that can be translated
    at generation time.
    """
    escape_literal = expression.expression  # the ESCAPE character node
    if not isinstance(escape_literal, exp.Literal) or not escape_literal.is_string:
        self.unsupported("LIKE ESCAPE requires a literal escape character.")
        return self.escape_sql(expression)

    esc_char = escape_literal.this
    if len(esc_char) != 1:
        self.unsupported("LIKE ESCAPE requires a single escape character.")
        return self.escape_sql(expression)
    if esc_char == "\\":
        # Backslash escape: BigQuery native -- just unwrap (Bug-6383).
        return self.sql(expression.this)

    # Non-backslash escape char (Bug-7911): translate the pattern.
    like_node = expression.this
    pattern_node = like_node.expression
    if not isinstance(pattern_node, exp.Literal) or not pattern_node.is_string:
        self.unsupported("LIKE ESCAPE with a custom escape requires a literal pattern.")
        return self.escape_sql(expression)

    pattern = pattern_node.this
    # Translate: scan character by character.
    translated: list[str] = []
    i = 0
    while i < len(pattern):
        ch = pattern[i]
        if ch == esc_char:
            # Next character is escaped by the custom escape char.
            if i + 1 < len(pattern):
                next_ch = pattern[i + 1]
                if next_ch in ("%", "_"):
                    # Escaped wildcard: emit backslash-escaped version.
                    translated.append("\\")
                    translated.append(next_ch)
                elif next_ch == esc_char:
                    # Escaped escape char: emit the literal char.
                    translated.append(esc_char)
                else:
                    self.unsupported("LIKE ESCAPE pattern contains an unsupported escape sequence.")
                    return self.escape_sql(expression)
                i += 2
            else:
                self.unsupported("LIKE ESCAPE pattern ends with the escape character.")
                return self.escape_sql(expression)
        elif ch == "\\":
            # Existing backslash: must be doubled for BigQuery's native
            # backslash escaping so it stays a literal backslash.
            translated.append("\\\\")
            i += 1
        else:
            translated.append(ch)
            i += 1

    # Build new LIKE node with translated pattern, no ESCAPE clause.
    new_pattern = exp.Literal.string("".join(translated))
    new_like = like_node.copy()
    new_like.set("expression", new_pattern)
    return self.sql(new_like)


if exp.Escape not in _BigQueryDialect.Generator.TRANSFORMS:
    _BigQueryDialect.Generator.TRANSFORMS[exp.Escape] = _bq_escape_sql


def _read_dialect_ladder(input_dialect: str | None) -> tuple[str, ...]:
    """Ordered sqlglot ``read`` dialects to try for a passthrough statement.

    The table-substitution path (``_substitute_table_names``) rewrites the
    physical table in PostgreSQL-canonical double-quoted form, so ``postgres``
    must always be attempted. But a passthrough authored in a non-PG dialect
    (``input_dialect`` carried on the logical query — e.g. a BigQuery client
    sending ``TIMESTAMP_TRUNC(col, MONTH)`` with backtick identifiers against a
    BigQuery-backed model) does NOT parse under ``read="postgres"``; without
    honouring the author's dialect the parse fails and the caller silently drops
    to a regex that cannot transpile dialect-specific FUNCTION syntax (Bug-6035).
    Try the author's dialect first when it differs, then ``postgres`` as the
    canonical fallback. The common PG-authored case parses under ``postgres`` on
    the first (and only) attempt, so its output is byte-identical to before.
    """
    _in = (input_dialect or "postgres").lower()
    if _in in ("postgresql",):
        _in = "postgres"
    if _in and _in != "postgres":
        return (_in, "postgres")
    return ("postgres",)


class PassthroughTranspileError(UnsupportedSQL):
    """Raised when a passthrough SQL statement cannot be safely transpiled to
    the target dialect because sqlglot could not parse it.

    Bug-7012: BigQuery treats double-quoted tokens as STRING LITERALS, not
    identifiers.  A regex-based identifier requote cannot disambiguate
    double-quoted identifiers from double-quoted string literals without
    silently corrupting results in BOTH directions:
      - Over-converting a literal to an identifier = silent wrong rows.
      - Under-converting an identifier (left double-quoted) = BigQuery reads
        it as a string constant = also silent wrong rows.
    Fail-loud is the only safe option when sqlglot cannot parse.

    Bug-7913: extended to Spark (and any backtick-quoting dialect where
    double-quoted tokens are string literals, the same silent-wrong class).
    """


# Bug-7913: dialects where PG double-quoted identifiers are silently
# interpreted as string literals.  Un-transpiled PG-quoted SQL reaching
# these targets produces constant-string columns (silent wrong values).
_STRING_LITERAL_QUOTE_DIALECTS: frozenset[str] = frozenset({
    "bigquery", "spark",
})


def _generate_sql(tree: exp.Expression, target_dialect: str, *, identify: bool = False) -> str:
    try:
        return tree.sql(dialect=target_dialect, identify=identify, unsupported_level=ErrorLevel.RAISE)
    except UnsupportedError as exc:
        raise SemanticBindingError(f"Cannot safely translate SQL to {target_dialect}: {exc}") from exc


def _render_for_dialect(
    tree: exp.Expression, target_dialect: str, *, pg_canonical: bool = True, schema: Schema | None = None,
    input_dialect: str = "postgres",
) -> str:
    """Shared final-render function: apply all pre-generation transforms and emit.

    F-006-02 render boundary: EVERY non-postgres emission of a full statement
    or an expression fragment tree MUST go through this function (or its public
    aliases ``render_tree_for_dialect`` / ``render_expression_for_dialect``) so
    the WEEK->ISOWEEK truncation+extraction rewrite (Bug-7917 / F-103-03), the
    Spark semi-additive reject, and the T-SQL semi-additive reject fire
    uniformly on ALL routes (source, aggregate, pocket, passthrough, raw, UDA,
    calc). No caller may bypass it with a direct ``.sql(dialect=<target>)`` —
    ``test_render_boundary_static.py`` fails the build if one does.

    ``pg_canonical``: True when the tree was parsed from PG-canonical SQL
    (the default for all internal paths). False when the tree was parsed from
    a non-PG-authored source (e.g. BQ-authored passthrough) -- in that case,
    the WEEK->ISOWEEK rewrite does NOT fire because the author explicitly
    chose WEEK for Sunday-start semantics.

    ``schema`` carries deployed source-column types where the caller owns a
    bound physical graph. It is optional for explicitly typed SQL fragments.

    PostgreSQL targets need no pre-generation transforms.
    """
    from src.rewrite.member_comparison import lower_member_comparison

    if target_dialect in ("postgres", "postgresql"):
        return _generate_sql(lower_member_comparison(tree, target_dialect), target_dialect)
    if target_dialect == "bigquery" and any(
        query.args.get("offset") is not None and query.args.get("limit") is None
        for query in tree.find_all(exp.Query)
    ):
        raise PassthroughTranspileError("BigQuery requires a LIMIT with OFFSET.")
    if pg_canonical:
        from sqlglot.optimizer.normalize_identifiers import normalize_identifiers
        from shared.sqlglot_compat import (
            SimilarToUnavailable, postgres_text_literal, rewrite_similar_to,
            rewrite_week_to_iso_week,
        )
        from shared.sqlglot_postgres_functions import (
            PostgresFunctionUnavailable, reject_unsupported_postgres_math, rewrite_postgres_functions,
        )

        # Resolve bare names as PostgreSQL does before quoting them for a
        # source with different case folding. Quoted physical names and
        # distinct quoted aliases retain their exact spelling.
        tree = normalize_identifiers(tree.copy(), dialect="postgres")
        tree = type_whole_number_averages(tree, target_dialect)
        tree = tree.transform(postgres_text_literal, copy=False)
        # One calendar owner is shared with KPI and time-variant rendering.
        tree = rewrite_week_to_iso_week(tree, target_dialect)
        try:
            tree = rewrite_similar_to(tree, target_dialect)
            # Converting BigQuery calendar syntax does not change the
            # authored semantics of the rest of the BigQuery expression.
            if input_dialect in {"postgres", "postgresql"}:
                # Serving resolves EXTRACT and numeric types before bucketing,
                # in rewrite_for_redshift below.
                tree = rewrite_postgres_functions(
                    tree, target_dialect, schema=schema, defer_redshift_expressions=True,
                )
            else:
                reject_unsupported_postgres_math(tree, target_dialect)
        except SimilarToUnavailable as exc:
            raise SemanticBindingError(f"The source cannot preserve {exc}.") from exc
        except PostgresFunctionUnavailable as exc:
            raise SemanticBindingError(str(exc)) from exc
    if (not pg_canonical or input_dialect not in {"postgres", "postgresql"}) and tree.find(exp.Filter):
        from shared.sqlglot_aggregate_filters import lower_aggregate_filters
        from shared.sqlglot_postgres_functions import PostgresFunctionUnavailable

        try:
            tree = lower_aggregate_filters(tree.copy(), target_dialect, schema=schema)
        except PostgresFunctionUnavailable as exc:
            raise SemanticBindingError(str(exc)) from exc
    # Bug-12451: forms Redshift does not accept (WIDTH_BUCKET, ISO
    # parts, month intervals, STRING_AGG ORDER BY, recursive CTE names, ...).
    if target_dialect == "redshift" and pg_canonical:
        from src.rewrite.redshift_rewrites import rewrite_for_redshift

        tree = rewrite_for_redshift(tree, schema=schema)
    if target_dialect == "snowflake" and pg_canonical:
        from src.rewrite.snowflake_rewrites import rewrite_for_snowflake

        tree = rewrite_for_snowflake(tree, schema=schema)
    if target_dialect == "bigquery" and pg_canonical and input_dialect in {"postgres", "postgresql"}:
        from src.rewrite.bigquery_rewrites import rewrite_for_bigquery

        tree = rewrite_for_bigquery(tree)
    tree = lower_member_comparison(tree, target_dialect)
    # Bug-7914 / Codex gate R2: for Spark, reject semi-additive patterns.
    if target_dialect == "spark":
        _reject_semi_additive_for_spark(tree)
    # Bug-7192-F5: for T-SQL, reject semi-additive patterns.
    if target_dialect == "tsql":
        _reject_semi_additive_for_tsql(tree)
        tree = _prepare_tsql_order_and_timestamps(tree)
        if pg_canonical:
            # PostgreSQL text keys carried in a literal relation are Unicode.
            # Preserve them through SQL Server's database code-page conversion.
            for values in tree.find_all(exp.Values):
                for literal in values.find_all(exp.Literal):
                    if literal.is_string and not literal.this.isascii():
                        literal.replace(exp.National(this=literal.this))
    # Bug-11979: an exact percentile stays exact (Spark) or is refused (SQL
    # Server) for every input; the shared owner also serves materialisation.
    from shared.sqlglot_postgres_functions import (
        PostgresFunctionUnavailable as _PercentileUnavailable,
        lower_ordered_set_percentiles,
    )

    try:
        tree = lower_ordered_set_percentiles(tree, target_dialect)
    except _PercentileUnavailable as exc:
        raise SemanticBindingError(str(exc)) from exc
    from shared.sqlglot_compat import ExactDecimalUnavailable

    try:
        from sqlglot.generator import Generator
        from shared.sqlglot_compat import postgres_text_literal

        tree = tree.transform(postgres_text_literal, copy=False)
        target = sqlglot.Dialect.get_or_raise(target_dialect)
        generator = target.generator_class
        if (tree.find(exp.ByteString) is not None and not target.BYTE_START
                and exp.ByteString not in generator.TRANSFORMS
                and generator.bytestring_sql is Generator.bytestring_sql):
            # SQLGlot's default fallback emits the payload as raw SQL when
            # the target has no byte delimiter. Refuse before source I/O.
            raise SemanticBindingError(
                "The source cannot safely render this byte literal; use a supported binary expression."
            )
        preserve_case = pg_canonical and (
            target.NORMALIZATION_STRATEGY == NormalizationStrategy.UPPERCASE
        )
        ctx = current_historical_read_context()
        if ctx is not None and pg_canonical and isinstance(tree, exp.Query):
            clause_kind = ctx.clause_kind_for(target_dialect)
            if not clause_kind or ctx.unpinnable:
                ctx.unpinnable = True
            else:
                pinned_tree = tree.copy()
                tables = attach_historical_read_to_query(
                    pinned_tree, clause_kind=clause_kind, moment=ctx.moment,
                )
                if not tables:
                    ctx.unpinnable = True
                else:
                    try:
                        rendered = _generate_sql(
                            pinned_tree, target_dialect, identify=preserve_case,
                        )
                    except SemanticBindingError:
                        rendered = _generate_sql(
                            tree, target_dialect, identify=preserve_case,
                        )
                        ctx.unpinnable = True
                        return rendered
                    ctx.record_pinned(tables)
                    return rendered
        return _generate_sql(tree, target_dialect, identify=preserve_case)
    except ExactDecimalUnavailable as exc:
        raise SemanticBindingError(str(exc)) from exc


def render_tree_for_dialect(
    tree: exp.Expression, target_dialect: str, *, pg_canonical: bool = True, schema: Schema | None = None,
    authored_dialect: str | None = None,
) -> str:
    """Public statement/fragment render boundary (F-006-02).

    The single sanctioned entry point for turning a PostgreSQL-canonical
    sqlglot AST (full statement OR expression fragment) into target-dialect
    SQL. Delegates to ``_render_for_dialect`` so every dialect-semantics guard
    (week numbering, semi-additive fail-loud) is applied uniformly. Callers in
    ``uda.py`` / ``aggregate.py`` / ``source_sql.py`` MUST use this (or
    ``render_expression_for_dialect``) instead of a raw
    ``tree.sql(dialect=target_dialect)``.

    For a tree parsed from user-authored SQL, ``authored_dialect`` determines
    which calendar rules the renderer must preserve.
    """
    if authored_dialect is None:
        return _render_for_dialect(tree, target_dialect, pg_canonical=pg_canonical, schema=schema)

    target = (target_dialect or "postgres").lower()
    read = authored_dialect.lower()
    # A storage schema describes the replaced relation. It cannot establish
    # the original operand types in the author's dialect.
    tree, converted = _normalize_authored_calendar(tree, read, target)
    return _render_for_dialect(
        tree, target, pg_canonical=read in {"postgres", "postgresql"} or converted,
        schema=schema, input_dialect=read,
    )


def _normalize_authored_calendar(
    tree: exp.Expression, read: str, target: str, *, schema=None,
) -> tuple[exp.Expression, bool]:
    """Lower BigQuery calendar syntax when crossing to another dialect."""
    if read != "bigquery" or target == read:
        return tree, False
    from shared.sqlglot_compat import rewrite_bigquery_week_to_postgres

    try:
        return rewrite_bigquery_week_to_postgres(tree, target_dialect=target, schema=schema), True
    except ValueError as exc:
        raise PassthroughTranspileError(str(exc)) from exc


def render_expression_for_dialect(
    expression: exp.Expression, target_dialect: str, *, pg_canonical: bool = True, schema: Schema | None = None,
) -> str:
    """Public fragment render boundary (F-006-02) — alias of
    :func:`render_tree_for_dialect` named for expression-fragment call sites
    (a WHERE fragment, a SELECT item, a GROUP BY item, a UDA expression).

    A bare expression is a valid sqlglot tree, so this is a thin alias; the
    separate name documents intent at the fragment emission sites and keeps
    the static ``.sql(dialect=...)`` ban readable.
    """
    return _render_for_dialect(expression, target_dialect, pg_canonical=pg_canonical, schema=schema)


def render_predicate_for_dialect(compiled, exec_dialect: str | None) -> str:
    """Render a bound policy fragment and prove its column references survived.

    Parsing with the recorded input dialect matters: BigQuery reads a
    PostgreSQL double-quoted column as text. No conversion is allowed when
    its input dialect cannot be established.
    """
    from decimal import Decimal

    from shared.aggregate_type_mapping import (
        bigquery_bigdecimal_value_fits, bigquery_exact_cast_type,
        floating_cast_type, numeric_column_shape,
    )
    from shared.security.predicate_compiler import (
        RowSecurityDialectError, _numeric_casts, _parse_predicate, _resolve_sqlglot_dialect,
    )

    sql = getattr(compiled, "sql_expression", None)
    if not sql:
        raise RowSecurityDialectError("compiled predicate has no SQL expression")
    src_token = getattr(compiled, "compile_connector", None)
    if not src_token:
        raise RowSecurityDialectError("compiled predicate carries no compile_connector")
    src = _resolve_sqlglot_dialect(src_token)
    dst = _resolve_sqlglot_dialect(exec_dialect)
    if src is None or dst is None:
        if src_token.strip().lower() == (exec_dialect or "").strip().lower():
            return sql
        raise RowSecurityDialectError(
            f"cannot prove a row-security predicate compiled for {src_token!r} "
            f"is safe to execute as {exec_dialect!r}"
        )

    where, columns = _parse_predicate(sql, src)
    ctx = current_historical_read_context()
    if ctx is not None and any(where.this.find_all(exp.Table)):
        # A row-security mapping subquery reads a separate source table; fail
        # closed so the build runs unpinned rather than claiming complete AS_OF
        # coverage across an unpinned policy table.
        ctx.unpinnable = True
    if getattr(compiled, "security_dimension_columns", ()) and not columns:
        raise RowSecurityDialectError(
            f"row-security predicate parses to no column reference under its compile dialect {src!r}"
        )
    if dst == src:
        return sql

    predicate = where.this
    cast_targets = getattr(compiled, "numeric_cast_targets", ()) or ()
    float_widths = getattr(compiled, "floating_cast_widths", ()) or ()
    native_types = getattr(compiled, "native_cast_types", ()) or ()
    casts = _numeric_casts(predicate)
    if len(casts) != len(cast_targets) or len(casts) != len(float_widths):
        raise RowSecurityDialectError("row-security numeric cast metadata does not match the predicate")
    try:
        for cast, target, width in zip(casts, cast_targets, float_widths, strict=True):
            if target and dst == "bigquery":
                shape = numeric_column_shape(target, "postgresql")
                target_type = bigquery_exact_cast_type(shape.precision, shape.scale)
                if target_type.is_type(exp.DType.BIGDECIMAL) and not bigquery_bigdecimal_value_fits(
                    Decimal(cast.this.this)
                ):
                    raise ValueError("row-security value exceeds the native BIGNUMERIC range")
                cast.set("to", target_type)
            elif target:
                cast.set("to", exp.DataType.build(target))
            elif width:
                cast.set("to", floating_cast_type(width, dst))
            elif cast.to.is_type(exp.DType.DECIMAL) and len(cast.to.expressions) == 2:
                # An exact literal for an unbounded source column already
                # carries its own precision and scale in canonical SQL.
                continue
            elif cast.to.is_type(exp.DType.MONEY) or cast.to.this in (
                exp.DataType.REAL_TYPES | exp.DataType.FLOAT_TYPES
            ):
                raise ValueError("row-security numeric cast has no recoverable column shape")

        # Legacy T-SQL fragments may still carry BIT instead of canonical BOOLEAN.
        for cast in predicate.find_all(exp.Cast):
            if cast.to.is_type(exp.DType.BIT) and not cast.to.expressions:
                cast.set("to", exp.DataType.build("BOOLEAN"))

        # Native datetime variants and bare BIGNUMERIC can have semantics
        # beyond the canonical cast. Restore them only at their source dialect.
        if native_types and dst == getattr(compiled, "source_dialect", None):
            for cast, target in zip(predicate.find_all(exp.Cast), native_types, strict=True):
                if target:
                    cast.set("to", exp.DataType.build(target, dialect=dst))
        rendered = render_expression_for_dialect(predicate, dst, pg_canonical=src == "postgres")
    except (ValueError, SemanticBindingError) as exc:
        raise RowSecurityDialectError(str(exc)) from exc

    _, rendered_columns = _parse_predicate(rendered, dst)
    if rendered_columns != columns:
        raise RowSecurityDialectError(
            f"row-security predicate did not survive {src!r} -> {dst!r} rendering: "
            f"columns {sorted(columns)} became {sorted(rendered_columns)}"
        )
    return rendered


class RewriteReparseError(Exception):
    """Raised when an internal rewrite reparse recovers a semantics-changed
    tree from malformed SQL (F-006-03).

    The top-level parser (``parsing/sql_parser.py``) already rejects any
    sqlglot recovery so a meaning-changed tree (e.g. ``WHERE x = 1 !!`` ->
    ``WHERE x = NOT 1``) never routes. Downstream rewrite helpers that must
    reparse (pocket table substitution, raw ORDER BY / WHERE preservation)
    independently reparsed with ``ErrorLevel.WARN``, silently accepting the
    same unsafe recovery. ``parse_one_strict`` raises this instead so those
    helpers fail loud in parity with the top-level parser.
    """


def parse_one_strict(sql: str, *, read: str = "postgres") -> exp.Expression:
    """Reparse *sql* in *read* dialect, rejecting any recovered parse error
    (F-006-03 fail-loud parity with the top-level parser).

    ``sqlglot.parse_one`` discards the Parser instance (and its ``errors``),
    so drive the dialect parser directly to keep access to ``parser.errors``.
    Any recovered error means real source SQL of that dialect would have been
    rejected; a recovered tree can carry altered semantics, so raise
    :class:`RewriteReparseError` rather than transform a meaning-changed tree.
    """
    _read = (read or "postgres").lower()
    if _read == "postgresql":
        _read = "postgres"
    sg_dialect = sqlglot.Dialect.get_or_raise(_read)
    tokens = sg_dialect.tokenize(sql)
    parser = sg_dialect.parser(error_level=sqlglot.ErrorLevel.WARN)
    trees = parser.parse(tokens, sql=sql)
    if parser.errors:
        raise RewriteReparseError(
            f"Refusing to reparse malformed SQL under a recovered tree "
            f"(read={_read}): {parser.errors[0]}"
        )
    try:
        return require_single_statement(trees)
    except SingleStatementError as exc:
        raise RewriteReparseError(str(exc)) from exc


def _requote_identifiers_for_bigquery(sql: str, input_dialect: str = "postgres", *, schema=None) -> str:
    """Convert ANSI double-quoted identifiers to BigQuery backtick quoting.

    BigQuery treats ``"value"`` as a *string literal*, not an identifier.
    Identifiers must use backtick quoting (`` `value` ``).

    Uses sqlglot to parse (honouring ``input_dialect``) and emit as BigQuery so
    string literals and dialect-specific function syntax are handled correctly.

    Bug-6035: previously the read side was hardcoded to ``postgres``, so a
    BigQuery-authored passthrough (backtick identifiers / BQ-native functions)
    failed the parse and fell through to a regex fallback. Threading
    ``input_dialect`` through the read ladder fixes this while keeping the
    PG-authored path byte-identical (postgres still parses first).

    Bug-7012: when sqlglot cannot parse the SQL under ANY candidate read
    dialect, raises :class:`PassthroughTranspileError` instead of attempting
    a regex requote.  A regex cannot disambiguate double-quoted identifiers
    from string literals on BigQuery, and both over-conversion and
    under-conversion produce silent wrong results.  Fail-loud is the only
    safe option.
    """
    for _read in _read_dialect_ladder(input_dialect):
        try:
            tree = parse_single_statement(sql, read=_read)
            # Codex gate R3: route through _render_for_dialect so WEEK->ISOWEEK
            # and all other pre-generation transforms fire.  pg_canonical=True
            # only when the read dialect is postgres (PG-canonical input);
            # a BQ-authored WEEK stays WEEK (author's explicit intent).
            _pg = _read in ("postgres", "postgresql")
            return _render_for_dialect(tree, "bigquery", pg_canonical=_pg, schema=schema)
        except SingleStatementError as exc:
            raise PassthroughTranspileError(str(exc)) from exc
        except (PassthroughTranspileError, SemanticBindingError, ExactQuantileUnavailable):
            raise
        except Exception:
            continue
    # Bug-7012: fail loud — no regex fallback.
    raise PassthroughTranspileError(
        "Cannot safely transpile this SQL to BigQuery: sqlglot could not "
        "parse it under any candidate dialect, and a regex identifier-requote "
        "cannot disambiguate double-quoted identifiers from string literals "
        "without silently corrupting results."
    )


def is_bare_session_keyword(
    node: exp.Expression, *, include_system_user: bool = True,
) -> bool:
    """Candidate session spellings used by the split refusal owner.

    PostgreSQL 15 column readers exclude SYSTEM_USER, an ordinary identifier
    there; the splitter keeps its existing conservative source-only decision.
    Quoted and qualified spellings always remain ordinary columns.
    """
    return (
        isinstance(node, exp.Column) and len(node.parts) == 1
        and not node.this.args.get("quoted")
        and node.name.upper() in {"USER", "CURRENT_ROLE", "SYSTEM_USER"}
        and (include_system_user or node.name.upper() != "SYSTEM_USER")
    )


def outer_node_preserves_runtime_semantics(
    node: exp.Expression, input_dialect: str, *, typed: bool = False,
) -> bool:
    """Whether an authored outer operation can keep its meaning on PostgreSQL.

    Source-authored weeks and integer shifts do not inherit the runtime's
    semantics. The input dialect does not identify the source engine or prove
    its shift width, overflow or sign behavior, even for literals, casts and
    CASE. Keep shifts at their source until equivalence is proven; this is
    translation eligibility, not another evaluator.

    The same owner checks temporal conversions before and after the split
    owner's SQLGlot typing pass. Source and runtime session time zones are
    independent. A timezone-bearing cast or constructor, or a coercion that
    consumes one, cannot silently inherit the runtime's defaults. An explicit
    zone over a proven naive timestamp can be projected as an instant; using
    that instant in another operation requires source-session semantics.
    """
    zoned_types = (exp.DataType.Type.TIMESTAMPTZ, exp.DataType.Type.TIMESTAMPLTZ,
                   exp.DataType.Type.TIMETZ)
    if isinstance(node, exp.Cast) and node.to.is_type(*zoned_types):
        return False
    temporal_types = exp.DataType.TEMPORAL_TYPES
    if isinstance(node, exp.Cast) and node.to.is_type(*temporal_types):
        value = node.this
        while isinstance(value, exp.Paren) or (
            isinstance(value, exp.Cast) and value.to.is_type(*exp.DataType.TEXT_TYPES)
        ):
            value = value.this
        # A string conversion can inherit DateStyle or another session format.
        # Only a calendar-shaped ISO literal survives harmless text wrappers.
        needs_literal_proof = (
            isinstance(value, exp.Literal) and value.is_string
        ) or (
            typed and (
                not isinstance(node.this.type, exp.DataType)
                or not node.this.type.is_type(*temporal_types)
            )
        )
        if needs_literal_proof:
            literal = value.this if isinstance(value, exp.Literal) and value.is_string else None
            target = node.to.this
            try:
                if target == exp.DataType.Type.DATE:
                    safe = bool(literal and re.fullmatch(r"\d{4}-\d{2}-\d{2}", literal))
                    if safe:
                        date.fromisoformat(literal)
                elif target in (exp.DataType.Type.TIME, exp.DataType.Type.TIME_NS):
                    safe = bool(literal and re.fullmatch(r"\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?", literal))
                    if safe:
                        time.fromisoformat(literal)
                else:
                    safe = bool(literal and re.fullmatch(
                        r"\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?)?", literal,
                    ))
                    if safe:
                        datetime.fromisoformat(literal)
            except ValueError:
                safe = False
            if not safe:
                return False
    if isinstance(node, (exp.Timestamp, exp.StrToTime, exp.UnixToTime)):
        # SQLGlot's TIMESTAMP annotation does not encode PostgreSQL's zoned
        # TO_TIMESTAMP overloads. Do not mistake it for a naive value.
        return False
    if typed:
        if (
            isinstance(node, (
                exp.Cast, exp.DPipe, exp.Func, exp.Like, exp.ILike,
                exp.RegexpLike, exp.RegexpILike, exp.SimilarTo,
            ))
            and isinstance(node.type, exp.DataType)
            and (node.type.is_type(*exp.DataType.TEXT_TYPES)
                 or isinstance(node, (
                     exp.Length, exp.StrPosition, exp.StartsWith, exp.EndsWith,
                     exp.Contains, exp.Like, exp.ILike, exp.RegexpLike,
                     exp.RegexpILike, exp.SimilarTo,
                 )))
            and any(
                isinstance(child.type, exp.DataType)
                and child.type.is_type(*temporal_types)
                for child in node.iter_expressions()
            )
        ):
            # Stringification inherits the source session's date/time format,
            # whether written as a cast, concatenation or a text function.
            return False
        if isinstance(node.type, exp.DataType) and node.type.is_type(*zoned_types):
            return False
        if isinstance(node, exp.AtTimeZone):
            zone = node.args.get("zone")
            parent = node.parent
            while isinstance(parent, exp.Paren):
                parent = parent.parent
            return (
                isinstance(node.this.type, exp.DataType)
                and node.this.type.is_type(exp.DataType.Type.TIMESTAMP)
                and isinstance(zone, exp.Literal) and zone.is_string
                and isinstance(parent, (exp.Alias, exp.Select))
            )
    if isinstance(node, (exp.BitwiseLeftShift, exp.BitwiseRightShift)):
        # PostgreSQL-authored SQL can target Snowflake or another source whose
        # integer widths differ from the PostgreSQL working area.
        return False
    if input_dialect in {"postgres", "postgresql"}:
        return True
    # SQL Server DATEFIRST and Snowflake WEEK_START/WEEK_OF_YEAR_POLICY
    # are source-session state, absent from the PostgreSQL work area. No
    # source-specific week/weekday operation is admitted without an equivalence proof.
    if isinstance(node, (exp.Week, exp.WeekOfYear, exp.YearOfWeek, exp.YearOfWeekIso,
                         exp.DayOfWeek, exp.DayOfWeekIso)):
        return False
    # Source date differences count unit boundaries (Snowflake, SQL Server,
    # Redshift; BigQuery MONTH/YEAR), and Snowflake weeks follow WEEK_START.
    # The PostgreSQL work area renders elapsed time, so none moves there.
    if isinstance(node, (exp.DateDiff, exp.DatetimeDiff, exp.TimestampDiff, exp.TsOrDsDiff, exp.TimeDiff)):
        return False
    # Snowflake week truncation and LAST_DAY also follow WEEK_START.
    if isinstance(node, (exp.DateTrunc, exp.TimestampTrunc, exp.DatetimeTrunc, exp.LastDay)):
        unit = node.args.get("unit")
    elif isinstance(node, exp.Extract):
        unit = node.this
    else:
        return True
    return not (isinstance(unit, exp.WeekStart) or (
        isinstance(unit, exp.Expression) and unit.name.upper() in {
            "WEEK", "ISOWEEK", "WEEKISO", "ISO_WEEK", "YEAROFWEEK", "YEAROFWEEKISO",
            "DOW", "DAYOFWEEK", "WEEKDAY", "DW", "ISODOW", "DAYOFWEEKISO",
            "DAYOFWEEK_ISO", "WEEKDAY_ISO", "DOW_ISO", "DW_ISO",
        }
    ))


def _translate_raw_sql(
    sql: str, target_dialect: str, input_dialect: str | None = "postgres", *, schema=None,
) -> str:
    """Parse the authored dialect, normalize once, then use the one renderer.

    Same-dialect SQL retains its authored calendar semantics. For translated
    SQL, the input parser supplies the AST and the shared BigQuery adapter
    converts its calendar semantics to canonical PostgreSQL. Keep that typed
    AST through the final render rather than serializing and reparsing it.
    A failed cross-dialect translation always refuses before dispatch.
    """
    target = (target_dialect or "postgres").lower()
    if target == "postgresql":
        target = "postgres"
    read = (input_dialect or "postgres").lower()
    if read == "postgresql":
        read = "postgres"
    if read == target:
        if target == "postgres":
            return _transpile_to_dialect(sql, target)
        return _requote_identifiers_for_bigquery(sql, read) if target == "bigquery" else sql
    if target == "bigquery" and read == "postgres":
        return _requote_identifiers_for_bigquery(sql, schema=schema)
    for candidate in _read_dialect_ladder(read):
        try:
            tree = parse_single_statement(sql, read=candidate)
            tree, _ = _normalize_authored_calendar(tree, candidate, target, schema=schema)
            return _render_for_dialect(tree, target, schema=schema, input_dialect=candidate)
        except SingleStatementError as exc:
            raise PassthroughTranspileError(str(exc)) from exc
        except (PassthroughTranspileError, SemanticBindingError, ExactQuantileUnavailable):
            raise
        except Exception:
            continue
    raise PassthroughTranspileError(
        f"Cannot safely transpile this SQL to {target}: sqlglot "
        "could not parse it under any candidate input dialect."
    )


def _reject_semi_additive_for_spark(tree: exp.Expression) -> exp.Expression:
    """Bug-7017 + Bug-7914 / Codex gate R2: fail-loud for Spark semi-additive.

    Spark's COLLECT_LIST drops the ORDER BY from ARRAY_AGG, making
    semi-additive LAST/FIRST_NON_EMPTY non-deterministic (Bug-7017).  The
    prior MAX_BY/MIN_BY rewrite (Bug-7017 fix) was sound for the canonical
    producer shape EXCEPT when the ORDER BY key has NULL values: PG
    ``ORDER BY d DESC`` is NULLS FIRST (picks NULL-keyed rows first), while
    Spark MAX_BY ignores NULL keys (skips them) -- a silent wrong-value
    divergence (Bug-7914, Codex gate R2 finding 3).

    Since column-type metadata (needed for a COALESCE sentinel that
    replicates PG NULL ordering) is not available at the AST-transform
    boundary, the safe interim is FAIL LOUD: raise SemanticBindingError so
    the router falls to the source route or surfaces a clear error.

    The metadata-based parity-safe rewrite remains the tracked architectural
    question in ``docs/questions/questions_spark-semi-additive-null-key-parity.md``.

    Pattern detected (sqlglot AST):
      Bracket(Paren(Filter(ArrayAgg(this=Order(...)), where=...)), [0])
    """
    for node in tree.walk():
        if not isinstance(node, exp.Bracket):
            continue
        inner = node.this
        if isinstance(inner, exp.Paren):
            inner = inner.this
        if not isinstance(inner, exp.Filter):
            continue
        agg = inner.this
        if not isinstance(agg, exp.ArrayAgg):
            continue
        order_node = agg.this
        if isinstance(order_node, exp.Order):
            ordered_list = list(order_node.find_all(exp.Ordered))
            is_desc = ordered_list[0].args.get("desc") if ordered_list else None
            behavior = "LAST_NON_EMPTY" if is_desc else "FIRST_NON_EMPTY"
        else:
            behavior = "LAST_NON_EMPTY/FIRST_NON_EMPTY"
        raise SemanticBindingError(
            f"Semi-additive {behavior} aggregation is not supported on "
            f"Spark targets without column-type metadata for NULL-ordering "
            f"parity. Spark COLLECT_LIST drops ORDER BY and MAX_BY ignores "
            f"NULL keys, diverging from PostgreSQL NULL-ordering semantics. "
            f"Use a non-semi-additive aggregation (SUM, MIN, MAX, AVG) or "
            f"query from a PostgreSQL or BigQuery source."
        )
    return tree


def _reject_semi_additive_for_tsql(tree: exp.Expression) -> exp.Expression:
    """Bug-7192-F5: reject ARRAY_AGG+ORDER+FILTER[0] for T-SQL (fail-loud).

    T-SQL has no ARRAY_AGG, no FILTER clause, and no array subscript
    operator. sqlglot emits these constructs verbatim, producing SQL that
    hard-fails on SQL Server. Unlike Spark (which has MAX_BY) and BigQuery
    (which has ARRAY_AGG with IGNORE NULLS), T-SQL has no single aggregate
    function that means "last/first non-null value ordered by time" --
    implementing this requires query-level restructuring (CROSS APPLY or
    correlated subquery) that cannot be expressed as a node-level AST
    transform.

    This pre-generation check detects the PG-canonical semi-additive
    pattern and raises SemanticBindingError with a clear diagnostic,
    preventing invalid SQL from reaching SQL Server. The check fires at
    the ``_transpile_to_dialect`` boundary (SQL Rule 1 compliant -- one
    site, not per-connector branches in callers).

    Pattern detected (sqlglot AST):
      Bracket(Paren(Filter(ArrayAgg(this=Order(...)), where=...)), [0])
    """
    for node in tree.walk():
        if not isinstance(node, exp.Bracket):
            continue
        inner = node.this
        if isinstance(inner, exp.Paren):
            inner = inner.this
        if not isinstance(inner, exp.Filter):
            continue
        agg = inner.this
        if not isinstance(agg, exp.ArrayAgg):
            continue
        # This IS the semi-additive ARRAY_AGG+FILTER+subscript pattern.
        # Determine direction for the error message.
        order_node = agg.this
        if isinstance(order_node, exp.Order):
            ordered_list = list(order_node.find_all(exp.Ordered))
            is_desc = ordered_list[0].args.get("desc") if ordered_list else None
            behavior = "LAST_NON_EMPTY" if is_desc else "FIRST_NON_EMPTY"
        else:
            behavior = "LAST_NON_EMPTY/FIRST_NON_EMPTY"
        raise SemanticBindingError(
            f"Semi-additive {behavior} aggregation is not supported on "
            f"SQL Server targets. T-SQL has no ARRAY_AGG, FILTER clause, "
            f"or array subscript; the PostgreSQL-canonical pattern cannot "
            f"be transpiled to valid T-SQL. Use a non-semi-additive "
            f"aggregation (SUM, MIN, MAX, AVG) or query from a "
            f"PostgreSQL, BigQuery, or Spark source."
        )
    return tree


def _transpile_to_dialect(sql: str, target_dialect: str, *, schema: Schema | None = None) -> str:
    """Transpile a PostgreSQL-canonical SQL string to *target_dialect* via SQLGlot.

    This is the single final translation step applied to every return path in
    ``_build_source_sql``.  All SQL construction inside that function uses
    PostgreSQL double-quoted identifiers and standard PostgreSQL syntax; this
    function is the only place where connector-native syntax (BigQuery backticks,
    SQL Server brackets, TSQL OFFSET/FETCH, etc.) is introduced.

    Require one strictly parsed statement before rendering any dialect.
    PostgreSQL keeps the validated SQL text, preserving its original spelling.
    """
    try:
        tree = parse_single_statement(sql, read="postgres")
        if target_dialect in ("postgres", "postgresql"):
            return sql
        # Codex gate R3: route through _render_for_dialect so all
        # pre-generation transforms fire uniformly.
        return _render_for_dialect(tree, target_dialect, schema=schema)
    except (PassthroughTranspileError, SemanticBindingError, ExactQuantileUnavailable):
        raise
    except SingleStatementError as exc:
        raise PassthroughTranspileError(
            f"Cannot safely transpile this SQL to {target_dialect}: {exc}"
        ) from exc
    except Exception as exc:
        raise PassthroughTranspileError(
            f"Cannot safely transpile this SQL to {target_dialect}: "
            f"a parse or generation error occurred and un-transpiled "
            f"PostgreSQL-canonical SQL is not valid {target_dialect}."
        ) from exc


def type_whole_number_averages(tree: exp.Expression, target_dialect: str) -> exp.Expression:
    """Apply the target's arithmetic to each generated whole-number average.

    ``weighted_average`` marks the division it builds for a whole-number
    input; an authored division of the same shape carries no marker and keeps
    its own arithmetic. A target whose own AVG of whole numbers is floating
    point divides a floating total; every other target divides exactly,
    without the scale-0 DECIMAL default that a bare NUMERIC cast has there.
    """
    from shared.aggregate_type_mapping import integer_avg_type
    from shared.connector_qualify import CONNECTOR_TO_SQLGLOT_DIALECT
    from shared.semantic.calculated_expression import (
        is_whole_number_average, numeric_dividend, release_whole_number_average,
    )

    dialect = CONNECTOR_TO_SQLGLOT_DIALECT.get(target_dialect, target_dialect)
    if dialect in ("postgres", "postgresql"):
        # The canonical division is already PostgreSQL's AVG of integers.
        return tree
    avg_type = integer_avg_type(dialect)
    for division in list(tree.find_all(exp.Div)):
        if is_whole_number_average(division):
            total = release_whole_number_average(division).copy()
            division.set("this", exp.Cast(
                this=total, to=exp.DataType.build(avg_type, dialect=dialect),
            ) if avg_type else numeric_dividend(total))
    return tree


def render_behaviour_probe(connector: str, probe: str | exp.Expression) -> str:
    """Render a literal connection probe with the serving SQL boundary.

    A probe statement that holds a generated average arrives as a tree, so
    it is typed exactly as the aggregate route types it when serving.
    """
    from shared.connector_qualify import CONNECTOR_TO_SQLGLOT, transpile_preview_sql

    if connector == "redshift":
        # Bug-13408/13423: the generic preview transliterator omits the
        # governed Redshift AVG rewrite and measures a different result type.
        if isinstance(probe, str):
            return _transpile_to_dialect(probe, "redshift")
        return _render_for_dialect(probe, "redshift")
    if not isinstance(probe, str):
        target = CONNECTOR_TO_SQLGLOT.get(connector, "postgres")
        probe = _generate_sql(type_whole_number_averages(probe.copy(), target), "postgres")
    return transpile_preview_sql(connector, probe, literal_probe=True)


def dialect_to_connector(dialect: str) -> str:
    """Public alias for dialect → connector mapping — used by router.py."""
    return _dialect_to_connector(dialect)


def dialect_from_connection_type(connector_type: str | None) -> str:
    """Public alias for connection_type → sqlglot dialect mapping — used by router.py."""
    return _dialect_from_connection_type(connector_type)
