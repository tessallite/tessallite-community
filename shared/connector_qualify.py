"""Unified object-name qualification and quoting for all connector types.

Every site that builds or quotes a table reference should use these
functions instead of hand-rolling connector-specific logic.

Connector types (canonical): ``postgresql``, ``bigquery``, ``hadoop_spark``,
``redshift``, ``snowflake``, ``sqlserver``.

Redshift uses the same double-quote identifier quoting as PostgreSQL.
SQL Server uses bracket quoting: ``[identifier]`` with ``]`` escaped as ``]]``.
"""
from __future__ import annotations

import re
from contextlib import nullcontext
from functools import lru_cache

import sqlglot
from sqlglot import exp
from sqlglot.dialects.bigquery import BigQuery
from sqlglot.optimizer.normalize_identifiers import normalize_identifiers

# SQLGlot may cache a generator on first use. Register the strict BigQuery
# decimal rule before any connector SQL is rendered through this owner.
from shared.sqlglot_compat import literal_probe_decimal_casts, register_bigquery_patches

register_bigquery_patches()

CONNECTOR_TO_SQLGLOT: dict[str, str] = {
    "postgresql": "postgres",
    "redshift": "postgres",
    "bigquery": "bigquery",
    "hadoop_spark": "spark",
    "databricks": "spark",
    "snowflake": "snowflake",
    "sqlserver": "tsql",
}


# Full SQL/type grammar differs from identifier quoting on Redshift. Keep
# that distinction explicit while sharing every other connector spelling.
CONNECTOR_TO_SQLGLOT_DIALECT: dict[str, str] = {
    **CONNECTOR_TO_SQLGLOT, "redshift": "redshift",
}


def transpile_preview_sql(connector: str, canonical_sql: str, *, literal_probe: bool = False) -> str:
    """Transpile canonical PostgreSQL SQL to the connector's dialect via sqlglot.

    Uses each connector's full SQL grammar: Redshift is translated by its own
    dialect (for example a ``VALUES`` list becomes ``UNION ALL``), not sent as
    PostgreSQL text.
    """
    target = CONNECTOR_TO_SQLGLOT_DIALECT.get(connector, "postgres")
    if target == "postgres":
        return canonical_sql
    with literal_probe_decimal_casts() if literal_probe else nullcontext():
        results = sqlglot.transpile(canonical_sql, read="postgres", write=target)
    return results[0] if results else canonical_sql


def qualify_table_name(
    connector: str,
    table_name: str,
    *,
    schema: str | None = None,
    project_id: str | None = None,
) -> str:
    """Build a fully-qualified dotted table name.

    Parameters
    ----------
    connector:
        Canonical connector type (``postgresql``, ``bigquery``, ``hadoop_spark``,
        ``redshift``, ``snowflake``).
    table_name:
        Bare table name (e.g. ``orders``).
    schema:
        Schema (PG), dataset (BQ), or database (Spark).
        For BQ, may already contain ``project_id.dataset`` — in that case
        *project_id* is not prepended again.
    project_id:
        GCP project ID (BQ only). Ignored for other connectors.

    Returns
    -------
    str
        The qualified name with dot separators, **unquoted**.
    """
    if not table_name:
        return table_name

    if connector == "bigquery":
        if schema and "." in schema:
            return f"{schema}.{table_name}"
        if schema and project_id:
            return f"{project_id}.{schema}.{table_name}"
        if schema:
            return f"{schema}.{table_name}"
        return table_name

    if schema:
        return f"{schema}.{table_name}"
    return table_name


def bigquery_dataset_parts(project: str | None, schema: str) -> tuple[str | None, str]:
    """An explicit dataset qualifier takes precedence over the billing project."""
    if "." in schema:
        project, schema = schema.rsplit(".", 1)
    return project, schema


def extract_dataset(connector: str, schema: str) -> str:
    """Return the bare dataset/schema name, stripping any project prefix.

    For BigQuery, ``tessallite-io.demo_data`` → ``demo_data``.
    For all other connectors the value is returned unchanged.
    """
    if not schema:
        return schema
    if connector == "bigquery" and "." in schema:
        return bigquery_dataset_parts(None, schema)[1]
    return schema


def _strip_existing_quotes(identifier: str) -> str:
    """Remove pre-existing dialect-specific quoting to avoid double-quoting."""
    if len(identifier) >= 2:
        if identifier.startswith('"') and identifier.endswith('"'):
            return identifier[1:-1].replace('""', '"')
        if identifier.startswith("`") and identifier.endswith("`"):
            return identifier[1:-1]
        if identifier.startswith("[") and identifier.endswith("]"):
            return identifier[1:-1].replace("]]", "]")
    return identifier


_GOOGLESQL_IDENTIFIER_ESCAPES = str.maketrans({
    "\\": "\\\\",
    "`": "\\`",
    "\a": "\\a",
    "\b": "\\b",
    "\f": "\\f",
    "\n": "\\n",
    "\r": "\\r",
    "\t": "\\t",
    "\v": "\\v",
})


def safe_ident(name: str) -> str:
    """Double-quote a SQL identifier using PostgreSQL quoting convention.

    Canonical quoting for SQL that will be processed by the query-router,
    which handles dialect-specific transpilation downstream.
    """
    return identifier_node(name, strip_existing=False).sql(dialect="postgres")


def identifier_node(identifier: str, *, strip_existing: bool = True) -> exp.Identifier:
    """A quoted identifier node; sqlglot applies each dialect's quoting.

    ``strip_existing`` removes quoting already written around the name, as
    ``quote_identifier`` does; ``safe_ident`` keeps the name exactly.
    """
    name = _strip_existing_quotes(identifier) if strip_existing else identifier
    return exp.Identifier(this=name, quoted=True)


def _identifier(name: str | exp.Identifier, strip_existing: bool) -> exp.Identifier:
    return name if isinstance(name, exp.Identifier) else identifier_node(name, strip_existing=strip_existing)


def table_node(
    dotted_name: str, alias: str | exp.Identifier | None = None, *, strip_existing: bool = True,
) -> exp.Table:
    """A quoted ``catalog.db.table`` reference node, optionally aliased.

    A string alias is quoted; pass an ``exp.Identifier`` to keep it bare.
    """
    parts = [identifier_node(part, strip_existing=strip_existing) for part in dotted_name.split(".")]
    if not dotted_name or len(parts) > 3:
        raise ValueError(f"Not a one- to three-part table name: {dotted_name!r}")
    table = exp.Table(
        this=parts[-1],
        db=parts[-2] if len(parts) > 1 else None,
        catalog=parts[-3] if len(parts) > 2 else None,
    )
    if alias is not None:
        table.set("alias", exp.TableAlias(this=_identifier(alias, strip_existing)))
    return table


_QUOTED_DOT = re.compile(r'"[^"]*\.[^"]*"|`[^`]*\.[^`]*`|\[[^\]]*\.[^\]]*\]')


def check_registrable_name(physical_name: str, *, connector: str | None = None) -> None:
    """Refuse a table name that :func:`registered_relation` would read as another table.

    The stored name separates its parts with dots, so no part can hold a dot
    itself (Bug-18778). A PostgreSQL connection reads its own database only,
    so three parts there mean a schema or table with a dot. Raises
    ``ValueError`` with the text shown to the user.
    """
    parts = physical_name.split(".")
    most, form = (2, "schema.table") if connector == "postgresql" else (3, "database.schema.table")
    if len(parts) > most or not all(part.strip() for part in parts) or _QUOTED_DOT.search(physical_name):
        raise ValueError(
            f"The table name {physical_name!r} cannot be used. Write it as {form}: each dot separates two names, "
            "so a schema or table whose own name contains a dot cannot be added. "
            "In the source, create a view whose schema and name have no dot, and add that view."
        )


def registered_relation(
    physical_name: str, alias: str | exp.Identifier | None = None,
) -> exp.Table:
    """The relation governed queries read for a registered model table.

    The stored ``physical_name`` is used as written: each dotted part is one
    identifier and a bare name resolves in the source session. No source
    default schema or dataset is applied, because governed SQL applies none.
    Every builder of a registered table's relation (preview, profiling,
    governed FROM clauses, validation probes) uses this one resolver, so a
    name such as ``public.[orders]`` addresses the same table everywhere.
    ``alias`` is attached as :func:`table_node` attaches it.
    """
    table = table_node(physical_name, alias, strip_existing=False)
    if any(not part.name for part in table.parts):
        raise ValueError("Registered physical table names cannot contain empty identifiers")
    return table


def registered_relation_sql(physical_name: str) -> str:
    """Canonical PostgreSQL reference to :func:`registered_relation`; transpile it with the statement."""
    return render_node(registered_relation(physical_name), "postgresql")


def physical_table_key(
    table: str | exp.Table,
    connector: str,
    *,
    default_project: str = "",
    registered: bool = False,
) -> tuple[str, ...]:
    """Identify a physical relation using the connector's identifier rules.

    Metadata and legacy footprints store bare catalogue spellings. SQL and
    explicitly quoted names retain the original identifier boundaries.
    """
    dialect = CONNECTOR_TO_SQLGLOT_DIALECT.get(connector, connector)
    parsed_name = isinstance(table, str)
    if isinstance(table, str):
        if registered and not any(char in table for char in '"`[]'):
            table = table_node(table)
        else:
            # Footprints use canonical PostgreSQL identifier quoting.
            read = "postgres" if registered and '"' in table else dialect
            table = sqlglot.parse_one(table, into=exp.Table, read=read)
    if (
        not isinstance(table.this, exp.Identifier)
        or (parsed_name and any(
            key not in {"this", "db", "catalog"} and value for key, value in table.args.items()
        ))
        or not all(isinstance(part, exp.Identifier) and part.name for part in table.parts)
    ):
        raise ValueError("Expected a physical table identifier")
    normalized = normalize_identifiers(table.copy(), dialect=dialect)
    names = tuple(part.name for part in normalized.parts)
    if connector == "bigquery" and len(names) == 2 and default_project:
        return (default_project, *names)
    return names


def column_node(
    table_alias: str | exp.Identifier, column: str, *, strip_existing: bool = True,
) -> exp.Column:
    """A quoted ``alias.column`` reference node (a bare ``exp.Identifier`` alias stays bare)."""
    return exp.Column(
        this=identifier_node(column, strip_existing=strip_existing),
        table=_identifier(table_alias, strip_existing),
    )


def render_source_relation(
    connector: str, catalog: str | None, schema: str | None, table: str,
) -> str:
    """Render physical identifier parts as stored, including a session-relative name."""
    if not table:
        raise ValueError("A source table name is required.")
    if connector == "bigquery" and schema:
        catalog, schema = bigquery_dataset_parts(catalog, schema)
    return ".".join(
        render_node(identifier_node(part, strip_existing=False), connector)
        for part in (catalog, schema, table) if part is not None
    )


class _GoogleSQLGenerator(BigQuery.Generator):
    def identifier_sql(self, expression: exp.Identifier) -> str:
        name = expression.name
        escaped = name.translate(_GOOGLESQL_IDENTIFIER_ESCAPES)
        if expression.quoted or escaped != name:
            return f"`{escaped}`"
        return super().identifier_sql(expression)


class _GoogleSQLTokenizer(BigQuery.Tokenizer):
    IDENTIFIER_ESCAPES = ["\\"]


# Keep standalone names, whole statements, and native SQL reparses on the same
# quoting rules. Separate classes also give SQLGlot fresh dispatch/lexer caches.
BigQuery.generator_class = _GoogleSQLGenerator
BigQuery.tokenizer_class = _GoogleSQLTokenizer


def render_node(node: exp.Expression, connector: str) -> str:
    """Render a node in *connector*'s own SQL, with this module's quoting rules."""
    dialect = CONNECTOR_TO_SQLGLOT.get(connector, "postgres")
    return node.sql(dialect=dialect)


def quote_identifier(connector: str, identifier: str) -> str:
    """Quote a single identifier for *connector* using sqlglot dialect handling."""
    if not identifier:
        return identifier
    return render_node(identifier_node(identifier), connector)


# Literal escaping diverges from identifier quoting for Redshift. Redshift uses
# the same double-quote IDENTIFIERS as PostgreSQL (so ``CONNECTOR_TO_SQLGLOT``
# maps it to ``postgres``), but its STRING LITERALS are backslash-aware — a
# backslash escapes the following character, unlike PostgreSQL under
# ``standard_conforming_strings``. Rendering a Redshift literal through the
# ``postgres`` dialect would NOT double a backslash, so a trailing-backslash
# value could escape its closing quote (SQL injection). Resolve literals through
# each connector's OWN dialect, which applies the correct per-dialect escaping.
# Bug-10485: derived from the one connector map; only Redshift differs.
_CONNECTOR_TO_LITERAL_DIALECT = CONNECTOR_TO_SQLGLOT_DIALECT


def quote_literal(connector: str, value: str) -> str:
    """Render *value* as a dialect-correct SQL **string literal** for *connector*.

    Use this for every client-derived value that must appear inline in generated
    SQL (e.g. an ``IN`` list of member names, an equality predicate). Never
    hand-roll ``"'" + v.replace("'", "''") + "'"`` — naive single-quote doubling
    is unsafe on backslash-aware dialects (BigQuery, Spark, Snowflake, Redshift,
    MySQL), where a trailing backslash escapes the closing quote and lets the
    value break out of the literal (SQL injection). ``sqlglot`` applies the
    correct per-dialect escaping (backslash doubling on those dialects, plain
    quote doubling on PostgreSQL), keeping the value contained on every
    connector.

    Fails closed: an unknown connector raises ``ValueError`` rather than
    silently falling back to PostgreSQL escaping, which would under-escape a
    backslash for any unlisted backslash-aware connector.

    Parameters
    ----------
    connector:
        Canonical connector type (``postgresql``, ``bigquery``, ``hadoop_spark``,
        ``redshift``, ``snowflake``, ``sqlserver``).
    value:
        The raw value to embed. Coerced to ``str`` (``None`` -> empty string).
    """
    dialect = _CONNECTOR_TO_LITERAL_DIALECT.get(connector)
    if dialect is None:
        raise ValueError(
            f"quote_literal: unknown connector {connector!r}; cannot safely "
            "render a SQL string literal (refusing to under-escape)."
        )
    text = "" if value is None else str(value)
    return exp.Literal.string(text).sql(dialect=dialect)


_TIMESTAMP_TYPES = frozenset({
    "TIMESTAMP",
    "TIMESTAMPTZ",
    "TIMESTAMP_TZ",
    "TIMESTAMP_LTZ",
    "TIMESTAMPLTZ",
    "TIMESTAMP_NTZ",
    "TIMESTAMPNTZ",
    "DATETIME",
    "DATETIME2",
    "SMALLDATETIME",
    "DATETIMEOFFSET",
})
_DATE_TYPES = frozenset({"DATE"})

# Source-reported timestamp spellings that carry a time zone. The renderer
# emits PostgreSQL-canonical SQL, so these all use the ``TIMESTAMPTZ`` literal
# form; the source dialect is still responsible for translating its own type
# token in ``canonical_timestamp_type`` below.
_TZ_AWARE_TIMESTAMP_TYPES = frozenset({
    "TIMESTAMPTZ",
    "TIMESTAMP_TZ",
    "TIMESTAMP_LTZ",
    "TIMESTAMPLTZ",
    "DATETIMEOFFSET",
})


def normalize_type_token(data_type: str | None) -> str:
    """Reduce a raw connector data-type spelling to its canonical leading token.

    Sources report the same logical type under many spellings: PostgreSQL's
    ``information_schema`` yields verbose forms such as
    ``timestamp without time zone`` / ``timestamp with time zone``, driver
    metadata may carry precision (``TIMESTAMP(3)``), while snapshots hold the
    short tokens (``DATE``, ``TIMESTAMPTZ``). Membership checks against the
    ``_DATE_TYPES`` / ``_TIMESTAMP_TYPES`` families must normalise first:
    upper-case, strip the precision parenthesis, and keep only the first word
    (dropping ``WITH/WITHOUT TIME ZONE`` qualifiers). Without this, a
    ``timestamp without time zone`` column is not recognised as a date anchor
    or a coercible join side (Bug intake 2026-07-07 variant-date-anchor).
    """
    head = (data_type or "").upper().split("(", 1)[0].strip()
    if not head:
        return ""
    return head.split()[0]


# sqlglot's own verdict on "this type carries a time zone". TIMESTAMPTZ is the
# absolute-instant type; TIMESTAMPLTZ is the session-local-zone variant. Both
# render PostgreSQL-canonical as ``TIMESTAMPTZ 'lit'``.
_TZ_AWARE_SQLGLOT_TYPES = frozenset({
    exp.DataType.Type.TIMESTAMPTZ,
    exp.DataType.Type.TIMESTAMPLTZ,
})

# The PostgreSQL-canonical spellings this module hands back.
_PG_TZ_AWARE_TOKEN = "TIMESTAMPTZ"
_PG_TZ_NAIVE_TOKEN = "TIMESTAMP"

# Preserved for the fallback: the tokens that DECLARE tz-awareness in their own
# spelling, whatever dialect reported them.
_SELF_DECLARED_TZ_TOKENS = _TZ_AWARE_TIMESTAMP_TYPES


@lru_cache(maxsize=2048)
def canonical_timestamp_type(data_type: str | None, connector: str | None) -> str | None:
    """Re-spell a SOURCE-reported timestamp type in PostgreSQL-canonical form.

    Bug-7918. Generated SQL is built PostgreSQL-canonical and transpiled by
    sqlglot (SQL rule 1), so a timestamp literal must be emitted as
    ``TIMESTAMP 'lit'`` for a tz-NAIVE column and ``TIMESTAMPTZ 'lit'`` for a
    tz-AWARE one. Deciding which requires the SOURCE dialect, because the token
    ``TIMESTAMP`` names a different type in different dialects:

    ==============  ==================  ================================
    Source          reports for its     PostgreSQL-canonical equivalent
                    absolute-instant
                    column
    ==============  ==================  ================================
    PostgreSQL      ``timestamptz``     ``TIMESTAMPTZ``
    BigQuery        ``timestamp``       ``TIMESTAMPTZ``  (``datetime`` is the naive one)
    Spark           ``timestamp``       ``TIMESTAMPTZ``
    Snowflake       ``timestamp_tz``    ``TIMESTAMPTZ``  (bare ``timestamp`` is naive)
    SQL Server      ``datetimeoffset``  ``TIMESTAMPTZ``  (``timestamp`` is a ROWVERSION)
    ==============  ==================  ================================

    A token-only check therefore mis-reads BigQuery: its introspection persists
    ``field_type`` verbatim (``"timestamp"``, see
    ``source_introspection.py:1303``), which normalises to ``TIMESTAMP`` and
    was rendered tz-naive — transpiling to ``CAST('lit' AS DATETIME)`` and
    failing on BigQuery with "No matching signature for operator >=".

    The dialect knowledge lives entirely in sqlglot's type parser; this
    function contains NO per-connector branch (SQL rule 1). Non-timestamp
    types are returned unchanged, so callers may pass any ``data_type``.

    Fails SAFE on anything it cannot prove: an unknown connector, an
    unparseable spelling, or ``None`` falls back to the self-declaring-token
    check, which is exactly the pre-Bug-7918 behaviour — the function never
    invents tz-awareness it cannot demonstrate and never discards tz-awareness
    the token itself declares.
    """
    normalized = normalize_type_token(data_type)
    if normalized not in _TIMESTAMP_TYPES:
        # Not a timestamp-family column: DATE, numerics, text, and the
        # dialect-specific spellings outside ``_TIMESTAMP_TYPES`` are the
        # caller's business, not this function's. Hand back the original.
        return data_type
    dialect = CONNECTOR_TO_SQLGLOT.get(connector or "")
    if dialect:
        # Try the RAW spelling first — ``timestamp with time zone`` only reads
        # as tz-aware while its qualifier words survive, and
        # ``normalize_type_token`` drops them. Fall back to the normalised
        # token so a precision/qualifier form sqlglot rejects still resolves.
        for candidate in (data_type, normalized):
            if not candidate:
                continue
            try:
                parsed = sqlglot.parse_one(candidate, into=exp.DataType, read=dialect)
            except Exception:
                continue
            return (
                _PG_TZ_AWARE_TOKEN
                if parsed.this in _TZ_AWARE_SQLGLOT_TYPES
                else _PG_TZ_NAIVE_TOKEN
            )
    return (
        _PG_TZ_AWARE_TOKEN
        if normalized in _SELF_DECLARED_TZ_TOKENS
        else _PG_TZ_NAIVE_TOKEN
    )


# Character types across supported connectors, as leading tokens after
# ``normalize_type_token`` (``character varying`` -> ``CHARACTER``).
TEXT_TYPE_TOKENS = frozenset({
    "TEXT", "VARCHAR", "CHAR", "CHARACTER", "STRING",
    "NVARCHAR", "NCHAR", "NTEXT", "VARCHAR2", "NVARCHAR2", "BPCHAR",
})


def is_text_type(data_type: str | None) -> bool:
    """True when ``data_type`` normalises to a character type."""
    return normalize_type_token(data_type) in TEXT_TYPE_TOKENS


def is_date_type(data_type: str | None) -> bool:
    """True when ``data_type`` normalises to DATE (no time of day)."""
    return normalize_type_token(data_type) in _DATE_TYPES


INTEGER_TYPE_TOKENS = frozenset({
    "INT", "INTEGER", "BIGINT", "SMALLINT", "TINYINT",
    "INT2", "INT4", "INT8", "INT64", "LONG",
})


def is_integer_type(data_type: str | None) -> bool:
    """True when ``data_type`` normalises to a whole-number type."""
    return normalize_type_token(data_type) in INTEGER_TYPE_TOKENS


def is_date_anchor_type(data_type: str | None) -> bool:
    """True when ``data_type`` normalises to a DATE or TIMESTAMP family token.

    Shared single source of truth for "can this column anchor time math"
    (window ORDER BY, calendar JOIN). Used by model-service window-variant
    admission (F-015-02) and query-router date-anchor resolution.
    """
    return normalize_type_token(data_type) in (_DATE_TYPES | _TIMESTAMP_TYPES)


def coerce_join_types(
    lhs_expr: str | exp.Expression, lhs_type: str | None,
    rhs_expr: str | exp.Expression, rhs_type: str | None,
) -> tuple[str | exp.Expression, str | exp.Expression]:
    """Wrap the TIMESTAMP side in CAST(... AS DATE) when joining DATE to TIMESTAMP.

    Returns the (possibly modified) pair of expressions unchanged when both
    sides are the same type family.  Uses ANSI ``CAST(... AS DATE)`` which
    transpiles correctly across all dialects via sqlglot.
    """
    lt = normalize_type_token(lhs_type)
    rt = normalize_type_token(rhs_type)
    def _as_date(expression: str | exp.Expression) -> str | exp.Expression:
        # Bug-5173: the coercion is a SQLGlot node. A node operand returns a
        # node; a string operand (connector-quoted CTAS text) stays an opaque
        # leaf and returns canonical PostgreSQL text.
        if isinstance(expression, exp.Expression):
            return exp.Cast(this=expression, to=exp.DataType.build("DATE", dialect="postgres"))
        return exp.Cast(
            this=exp.Var(this=expression),
            to=exp.DataType.build("DATE", dialect="postgres"),
        ).sql(dialect="postgres")

    if lt in _TIMESTAMP_TYPES and rt in _DATE_TYPES:
        return _as_date(lhs_expr), rhs_expr
    if lt in _DATE_TYPES and rt in _TIMESTAMP_TYPES:
        return lhs_expr, _as_date(rhs_expr)
    return lhs_expr, rhs_expr


def join_on(
    lhs: exp.Expression, lhs_type: str | None, rhs: exp.Expression, rhs_type: str | None,
) -> exp.EQ:
    """The ``lhs = rhs`` join equality, with the DATE/TIMESTAMP coercion applied."""
    lhs, rhs = coerce_join_types(lhs, lhs_type, rhs, rhs_type)
    return exp.EQ(this=lhs, expression=rhs)


def quote_table_ref(connector: str, dotted_name: str) -> str:
    """Quote each segment of a dotted table reference.

    ``my-project.dataset.table`` becomes:

    - **PostgreSQL / Redshift / Snowflake**: ``"my-project"."dataset"."table"``
    - **BigQuery / Spark**: `` `my-project`.`dataset`.`table` ``
    """
    if not dotted_name:
        return dotted_name

    parts = dotted_name.split(".")
    return ".".join(quote_identifier(connector, p) for p in parts)
