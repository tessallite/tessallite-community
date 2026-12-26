"""Dialect-specific DDL emitters for calendar tables.

Column expressions are built once as canonical PostgreSQL SQLGlot nodes and
rendered in the target dialect.  The date-generation source and the DDL
statements are per-dialect node trees, rendered by ``_CalendarDdl`` with the
line layout this emitter has always written (Bug-5173).

Calendar types:
- standard / fiscal: year, half, quarter, month, week, day
- iso_week: iso_year, iso_week, iso_day_of_week
- retail_445: NRF 4-5-4 retail calendar
- thai_buddhist: Thai solar calendar (Gregorian + 543 year offset)
- hijri: Islamic calendar (requires hijri-converter package)

Pure functions: no side effects, no DB connection.
"""
from __future__ import annotations

import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date

from sqlglot import exp

from shared.connector_qualify import quote_identifier, quote_table_ref
from shared.connector_qualify import CONNECTOR_TO_SQLGLOT as _CONNECTOR_TO_SQLGLOT
from shared.connector_qualify import CONNECTOR_TO_SQLGLOT_DIALECT as _CONNECTOR_TO_SQLGLOT_DIALECT
from shared.semantic.fiscal_year_labels import (
    DEFAULT_FISCAL_YEAR_LABEL_FORMAT,
    extract_fiscal_year_label_format,
    render_fiscal_year_label,
)
from shared.semantic.calendar_types import DEFAULT_RETAIL_WEEK_PATTERN, RETAIL_WEEK_PATTERNS
from shared.semantic.sql_nodes import CanonicalPostgres, call, case_when, fragment, number, paren, typed_literal

from shared.semantic.calendar_types import CALENDAR_TYPES


CALENDAR_DIALECTS = frozenset({"postgresql", "bigquery", "hadoop_spark", "databricks", "redshift", "snowflake", "sqlserver"})


# Calendar types whose period boundaries (year / half / quarter / month /
# week / day partitions) can be computed directly from the fact date column
# with date arithmetic — no physical calendar table required:
#
#   standard       — Gregorian, ISO week numbering.
#   fiscal         — offset arithmetic from fiscal_year_start_month.
#   iso_week       — ISO 8601 week-numbering year / week / weekday.
#   thai_buddhist  — Gregorian + 543. The year LABEL differs, but the
#                    period PARTITIONING is identical to Gregorian (a
#                    constant offset is a bijection on the year key), so the
#                    expression path produces business-correct buckets.
#
# The remaining types need a materialised calendar table because their
# period boundaries cannot be derived from the Gregorian date with simple
# arithmetic:
#
#   retail_445     — NRF 4-5-4 week/period grid (Sunday nearest Feb 1 anchor).
#   hijri          — lunar calendar (library-computed per-date mapping).
#
# IMPORTANT: this constant governs the QUERY-TIME expression path only
# (query-router preflight and the variant emitter in time_variants_sql.py).
# It does NOT constrain the DDL emitter.  The DDL emitter creates a
# physical reference calendar table and may use row-materialised output
# (e.g. iso_week — Bug-6240) even for expression-capable types, because
# the DDL path and the query-time path are independent: the DDL path
# must produce correct SQL on every dialect for table creation, while the
# query-time path computes period boundaries inline on the fact query.
#
# F-016-04 / F-016-09: this is the single source of truth for the
# expression-vs-table decision. Callers (the query-router preflight and the
# variant emitter) import it rather than maintaining parallel literal sets.
EXPRESSION_CAPABLE_CALENDAR_TYPES = frozenset({
    "standard", "fiscal", "iso_week", "thai_buddhist",
})

# Calendar types that REQUIRE a bound calendar table for time-variant
# computation. Period math against the bare fact date would silently return
# Gregorian numbers (F-016-09), so the query path must fail loud when one of
# these is configured but no calendar table is bound.
TABLE_BOUND_CALENDAR_TYPES = CALENDAR_TYPES - EXPRESSION_CAPABLE_CALENDAR_TYPES

STANDARD_COLUMNS = {
    "date_column": "date_key",
    "year_column": "year_no",
    "half_column": "half_no",
    "quarter_column": "quarter_no",
    "month_column": "month_no",
    "week_column": "week_no",
    "day_column": "day_no",
}

FISCAL_PERIOD_COLUMN = "fiscal_period_no"
FISCAL_COLUMNS = {**STANDARD_COLUMNS, "month_column": FISCAL_PERIOD_COLUMN}

ISO_WEEK_COLUMNS = {
    "date_column": "date_key",
    "year_column": "iso_year",
    "week_column": "iso_week",
    "day_column": "iso_day_of_week",
}

RETAIL_445_COLUMNS = {
    "date_column": "date_key",
    "year_column": "retail_year",
    "quarter_column": "retail_quarter",
    "month_column": "retail_period",
    "week_column": "retail_week",
}

THAI_BUDDHIST_COLUMNS = {
    "date_column": "date_key",
    "year_column": "thai_year",
    "half_column": "half_no",
    "quarter_column": "quarter_no",
    "month_column": "month_no",
    "week_column": "week_no",
    "day_column": "day_no",
}

HIJRI_COLUMNS = {
    "date_column": "date_key",
    "year_column": "hijri_year",
    "month_column": "hijri_month",
    "day_column": "hijri_day",
}

CALENDAR_COLUMN_SETS: dict[str, dict[str, str]] = {
    "standard": STANDARD_COLUMNS,
    "fiscal": FISCAL_COLUMNS,
    "iso_week": ISO_WEEK_COLUMNS,
    "retail_445": RETAIL_445_COLUMNS,
    "thai_buddhist": THAI_BUDDHIST_COLUMNS,
    "hijri": HIJRI_COLUMNS,
}


class _CalendarDdl(CanonicalPostgres):
    """The calendar DDL layout over the canonical generator.

    Every statement is one node tree. Each dialect's source clause is already
    written in that dialect's own syntax (named calls keep their written
    spelling), so this generator only prints it. Node ``meta`` keeps the
    spellings this emitter has always written: ``colon`` casts (``'x'::date``),
    ``bare`` aliases (``generate_series(...) d``), ``spaced`` CTE column lists
    and ``row_lines`` VALUES with one row per line.
    """

    NORMALIZE_FUNCTIONS = False

    class Generator(CanonicalPostgres.Generator):
        PROPERTIES_LOCATION = {
            **CanonicalPostgres.Generator.PROPERTIES_LOCATION,
            exp.FileFormatProperty: exp.Properties.Location.POST_WITH,
        }

        def cast_sql(self, expression: exp.Cast, safe_prefix: str | None = None) -> str:
            spelling = expression.meta.get("colon")
            if spelling:
                return self.sql(expression, "this") + "::" + spelling
            return super().cast_sql(expression, safe_prefix)

        def alias_sql(self, expression: exp.Alias) -> str:
            if expression.meta.get("bare"):
                return self.sql(expression, "this") + " " + self.sql(expression, "alias")
            return super().alias_sql(expression)

        def table_sql(self, expression: exp.Table, sep: str = " AS ") -> str:
            return super().table_sql(expression, " " if expression.meta.get("bare") else sep)

        def tablealias_sql(self, expression: exp.TableAlias) -> str:
            rendered = super().tablealias_sql(expression)
            if expression.meta.get("spaced") and expression.columns:
                name = self.sql(expression, "this")
                return name + " " + rendered[len(name):]
            return rendered

        def values_sql(self, expression: exp.Values, values_as_table: bool = True) -> str:
            if not expression.meta.get("row_lines"):
                return super().values_sql(expression, values_as_table)
            rows = (",\n" + _INDENT).join(self.sql(row) for row in expression.expressions)
            alias = self.sql(expression, "alias")
            return "VALUES\n" + _INDENT + rows + ("\nAS " + alias if alias else "")

        def properties_sql(self, expression: exp.Properties) -> str:
            # ``USING parquet`` sits on the CREATE line, before ``AS``.
            return "".join(" " + self.sql(prop) for prop in expression.expressions)

        def fileformatproperty_sql(self, expression: exp.FileFormatProperty) -> str:
            return "USING " + expression.name


_INDENT = "    "


def _render(node: exp.Expression) -> str:
    """One clause or statement on one line."""
    return _CalendarDdl().generate(node)


def _render_lines(node: exp.Expression) -> str:
    """A statement with one SELECT column per line (``SELECT\\n    a,\\n    b\\nFROM ...``)."""
    return _CalendarDdl().generate(node, pretty=True, pad=4, indent=4, max_text_width=sys.maxsize)


def _clause_lines(select: exp.Select, depth: int) -> str:
    """A subquery body with each clause on its own line, indented *depth* levels.

    A FROM subquery is laid out the same way one level deeper.
    """
    head = select.copy()
    source, joins, where = head.args.get("from_"), head.args.get("joins") or [], head.args.get("where")
    for key in ("from_", "joins", "where"):
        head.set(key, None)
    lines = [_render(head)]
    if source is not None:
        item = source.this
        if isinstance(item, exp.Subquery) and isinstance(item.this, exp.Select):
            item = exp.Subquery(this=fragment(_block_body(item.this, depth + 1)), alias=item.args.get("alias"))
        lines.append(" ".join([_render(exp.From(this=item.copy())), *[_render(join).strip() for join in joins]]))
    if where is not None:
        lines.append(_render(where).lstrip())
    return "\n".join(_INDENT * depth + line for line in lines)


def _block_body(select: exp.Select, depth: int) -> str:
    """The text between a subquery's parentheses: its clause lines, then the closing indent."""
    return "\n" + _clause_lines(select, depth) + "\n" + _INDENT * (depth - 1)


def _block(select: exp.Select, alias: str | None = None) -> exp.Expression:
    """A FROM-clause subquery laid out one clause per line."""
    sub = exp.Subquery(this=fragment(_block_body(select, 1)))
    if alias:
        sub.set("alias", exp.TableAlias(this=exp.to_identifier(alias)))
    return fragment(_render(sub))


def _int(node: exp.Expression) -> exp.Cast:
    return exp.Cast(this=node, to=exp.DataType.build("INT"))


def _extract(unit: str, date_node: exp.Expression) -> exp.Extract:
    return exp.Extract(this=exp.var(unit), expression=date_node.copy())


def _colon_cast(node: exp.Expression, type_name: str) -> exp.Cast:
    """``x::type``: renders as ``CAST`` everywhere but the source clause."""
    cast = exp.Cast(this=node, to=exp.DataType.build(type_name.upper()))
    cast.meta["colon"] = type_name
    return cast


def _sql_cast(node: exp.Expression, type_name: str) -> exp.Cast:
    return exp.Cast(this=node, to=exp.DataType.build(type_name))


def _transpile(node: exp.Expression, dialect: str) -> str:
    """Render a canonical PostgreSQL node in the target dialect."""
    return node.sql(dialect=_CONNECTOR_TO_SQLGLOT.get(dialect, "postgres"))


class _DialectConfig:
    """Encapsulates dialect-specific DDL patterns that sqlglot cannot transpile."""

    __slots__ = (
        "table_format", "supports_pk", "connector_name", "date_source_fn",
        "row_table_emitter", "iso_week_unit", "fill_strategy",
    )

    def __init__(
        self,
        table_format: str | None,
        supports_pk: bool,
        date_source_fn: "type[_DateSource]",
        row_table_emitter: "type[_RowTableEmitter]",
        connector_name: str = "postgresql",
        iso_week_unit: str = "WEEK",
        fill_strategy: str = "merge",
    ):
        # ``table_format``: the CTAS ``USING <format>`` clause (Hive/Spark
        # parquet), or None for the dialect's default table format.
        self.table_format = table_format
        self.supports_pk = supports_pk
        # Bug-7206: connector name used for identifier quoting via
        # quote_table_ref. Every dialect must quote identifiers to prevent
        # SQL injection through table names containing semicolons or other
        # SQL metacharacters.
        self.connector_name = connector_name
        self.date_source_fn = date_source_fn
        self.row_table_emitter = row_table_emitter
        # Bug-6568: the EXTRACT unit that yields an ISO-8601 week number on this
        # dialect. PostgreSQL/Redshift/Spark ``WEEK`` is already ISO (Monday-
        # anchored, week 1 = the week with the first Thursday), but BigQuery /
        # Snowflake ``WEEK`` is Sunday-anchored and non-ISO — those must use the
        # ``ISOWEEK`` unit (sqlglot renders it as BigQuery ``EXTRACT(ISOWEEK …)``
        # and Snowflake ``DATE_PART(WEEKISO, …)``). This keeps the materialised
        # ``week_no`` column ISO-consistent across every source dialect instead
        # of silently diverging on BigQuery/Snowflake.
        self.iso_week_unit = iso_week_unit
        # Bug-13236 (owner 2026-11-07): how shared.semantic.calendar_build fills a
        # calendar idempotently on this dialect, keyed on date_key: "merge"
        # (MERGE), "upsert" (INSERT ... ON CONFLICT), "replace" (DELETE, then
        # INSERT) or "overwrite" (INSERT OVERWRITE, for tables without MERGE or
        # DELETE).
        self.fill_strategy = fill_strategy

    def ddl_wrapper(
        self,
        table_name: str,
        select: exp.Select,
        pk_col: str | None = "date_key",
        cte_prefix: str = "",
    ) -> str:
        # F-016-06: ``cte_prefix`` (a top-level ``WITH`` clause) is injected
        # between ``CREATE TABLE t AS`` and the SELECT so a dialect whose day
        # spine is a recursive CTE (Redshift) renders valid SQL. It is empty for
        # every dialect whose source is a plain FROM-clause subquery.
        create = exp.Create(
            this=fragment(table_name), kind="TABLE",
            expression=fragment(cte_prefix + _render_lines(select)),
        )
        if self.table_format:
            create.set("properties", exp.Properties(expressions=[
                exp.FileFormatProperty(this=exp.var(self.table_format)),
            ]))
        ddl = _render_lines(create) + ";\n"
        if pk_col and self.supports_pk:
            ddl += _render(_add_primary_key(table_name, pk_col, self.connector_name)) + ";\n"
        return ddl

    def iso_week_sql(self, date_node: exp.Expression, dialect: str) -> str:
        """Return the target-dialect ISO-8601 week-number expression.

        Built from the dialect's ISO week unit and rendered through sqlglot so
        the ``INT`` cast and function form match the sibling period columns.
        """
        return _transpile(_int(_extract(self.iso_week_unit, date_node)), dialect)

    def iso_week_expr(self, date_alias: str, dialect: str) -> str:
        """``iso_week_sql`` for a date expression given as PostgreSQL text."""
        return self.iso_week_sql(exp.maybe_parse(date_alias, dialect="postgres"), dialect)


def _add_primary_key(table_name: str, pk_col: str, connector: str) -> exp.Alter:
    return exp.Alter(this=fragment(table_name), kind="TABLE", actions=[
        exp.AddConstraint(expressions=[exp.PrimaryKey(expressions=[fragment(quote_identifier(connector, pk_col))])]),
    ])


class _DateSource:
    @staticmethod
    def generate(s: str, e: str) -> tuple[exp.Expression, exp.Expression]:
        """Return ``(date_node, from_item)``: the SELECT-list date reference
        and the FROM-clause source that yields one row per day in ``[s, e]``."""
        raise NotImplementedError

    @staticmethod
    def cte(s: str, e: str) -> str:
        """Optional top-level ``WITH`` prefix a dialect needs before the
        SELECT (e.g. a recursive CTE date spine). Empty for dialects whose
        source is a plain FROM-clause subquery. F-016-06."""
        return ""

    @classmethod
    def fill_cte(cls, s: str, e: str) -> str:
        """The date spine used by the two-step fill."""
        return cls.cte(s, e)


class _PgDateSource(_DateSource):
    @staticmethod
    def generate(s: str, e: str) -> tuple[exp.Expression, exp.Expression]:
        series = call(
            "generate_series",
            _colon_cast(exp.Literal.string(s), "date"),
            _colon_cast(exp.Literal.string(e), "date"),
            _colon_cast(exp.Literal.string("1 day"), "interval"),
        )
        source = exp.Alias(this=series, alias=exp.to_identifier("d"))
        source.meta["bare"] = True
        return _colon_cast(exp.column("d"), "date"), source


class _RedshiftDateSource(_DateSource):
    # F-016-06: Redshift's ``generate_series`` is a LEADER-NODE-ONLY function
    # and cannot be used in ``CREATE TABLE AS`` (which runs on the compute
    # nodes) — the previous config reused ``_PgDateSource`` and every
    # standard/fiscal/thai calendar DDL failed on Redshift. The portable
    # replacement is a recursive CTE, which Redshift supports (``WITH
    # RECURSIVE``) but only at the TOP of the query, so the day spine is emitted
    # as a ``cte()`` prefix and the FROM clause simply references it.
    # Bug-12154: Redshift's DATEADD returns TIMESTAMP, so the recursive step is
    # cast back to DATE; otherwise Redshift refuses the CTE ("Datatype mismatch
    # in recursive CTE") and no calendar table can be built.
    @staticmethod
    def generate(s: str, e: str) -> tuple[exp.Expression, exp.Expression]:
        return exp.column("date_key"), exp.to_table("date_seq")

    @staticmethod
    def cte(s: str, e: str) -> str:
        date_key = exp.column("date_key")
        seed = exp.Select(expressions=[_sql_cast(exp.Literal.string(s), "DATE")])
        step = exp.Select(expressions=[
            _sql_cast(call("DATEADD", exp.var("day"), number(1), date_key.copy()), "DATE"),
        ]).from_("date_seq").where(exp.LT(this=date_key.copy(), expression=_sql_cast(exp.Literal.string(e), "DATE")))
        spine = exp.Union(this=fragment(_render(seed)), expression=fragment(_render(step)), distinct=False)
        alias = exp.TableAlias(this=exp.to_identifier("date_seq"), columns=[exp.to_identifier("date_key")])
        alias.meta["spaced"] = True
        with_ = exp.With(recursive=True, expressions=[exp.CTE(this=spine, alias=alias)])
        return _render_lines(with_) + "\n"

    @staticmethod
    def fill_cte_node(s: str, e: str) -> exp.With:
        """A finite day spine for INSERT; the one-script DDL stays unchanged.

        Ten literal digits crossed as many times as the date span needs yield
        every offset once. This avoids one Redshift recursive step per day.
        Period columns still come from the existing calendar SELECT.
        """
        span = (date.fromisoformat(e) - date.fromisoformat(s)).days + 1
        digits_needed = len(str(span - 1))
        def quoted(name: str) -> exp.Expression:
            return fragment(quote_identifier("redshift", name))

        digits = exp.Select(expressions=[exp.Alias(this=number(0), alias=quoted("n"))])
        for digit in range(1, 10):
            digits = exp.Union(this=digits, expression=exp.select(number(digit)), distinct=False)
        digit_cte = exp.CTE(this=digits, alias=exp.TableAlias(this=quoted("calendar_digits")))

        offset: exp.Expression = exp.Column(this=quoted("n"), table=quoted("d0"))
        spine = exp.select().from_(exp.Table(
            this=quoted("calendar_digits"), alias=exp.TableAlias(this=quoted("d0")),
        ))
        for place in range(1, digits_needed):
            alias = f"d{place}"
            spine = spine.join(exp.Table(
                this=quoted("calendar_digits"), alias=exp.TableAlias(this=quoted(alias)),
            ), join_type="CROSS")
            term = exp.Mul(
                this=exp.Column(this=quoted("n"), table=quoted(alias)),
                expression=number(10 ** place),
            )
            offset = exp.Add(this=offset, expression=term)
        day = _sql_cast(exp.DateAdd(
            this=_sql_cast(exp.Literal.string(s), "DATE"),
            expression=offset.copy(), unit=exp.var("DAY"),
        ), "DATE")
        spine = spine.select(exp.Alias(this=day, alias=quoted("date_key")))
        spine = spine.where(exp.LT(this=offset, expression=number(span)))
        date_cte = exp.CTE(this=spine, alias=exp.TableAlias(
            this=quoted("date_seq"), columns=[quoted("date_key")],
        ))
        return exp.With(expressions=[digit_cte, date_cte])

    @classmethod
    def fill_cte(cls, s: str, e: str) -> str:
        return cls.fill_cte_node(s, e).sql(dialect=_CONNECTOR_TO_SQLGLOT_DIALECT["redshift"]) + "\n"


class _BqDateSource(_DateSource):
    @staticmethod
    def generate(s: str, e: str) -> tuple[exp.Expression, exp.Expression]:
        days = call(
            "UNNEST",
            call("GENERATE_DATE_ARRAY", typed_literal("DATE", s), typed_literal("DATE", e), exp.var("INTERVAL 1 DAY")),
        )
        return exp.column("date_key"), exp.Alias(this=days, alias=exp.to_identifier("date_key"))


class _SparkDateSource(_DateSource):
    @staticmethod
    def generate(s: str, e: str) -> tuple[exp.Expression, exp.Expression]:
        days = call("explode", call(
            "sequence", call("to_date", exp.Literal.string(s)), call("to_date", exp.Literal.string(e)),
            exp.var("interval 1 day"),
        ))
        return exp.column("date_key"), _block(exp.Select(expressions=[exp.alias_(days, "date_key")]))


class _SnowflakeDateSource(_DateSource):
    @staticmethod
    def generate(s: str, e: str) -> tuple[exp.Expression, exp.Expression]:
        # Bug-12987: GENERATOR requires a literal, even for fixed date bounds.
        days = (date.fromisoformat(e) - date.fromisoformat(s)).days + 1
        offset = exp.Sub(
            this=exp.Window(this=exp.RowNumber(), order=exp.Order(expressions=[call("seq4")])),
            expression=number(1),
        )
        day = call("DATEADD", exp.var("DAY"), offset, typed_literal("DATE", s))
        rows = call("TABLE", call("GENERATOR", exp.Kwarg(this=exp.var("ROWCOUNT"), expression=number(days))))
        return exp.column("date_key"), _block(exp.Select(expressions=[exp.alias_(day, "date_key")]).from_(rows))


class _SqlServerDateSource(_DateSource):
    # The rebuild script needs SQL Server 2016 or later for DROP TABLE IF EXISTS.
    # The catalogue-derived numbers spine avoids GENERATE_SERIES, which needs
    # SQL Server 2022 and compatibility level 160. A self join on
    # sys.all_objects supplies the rows for contiguous, bounded date offsets.
    @staticmethod
    def generate(s: str, e: str) -> tuple[exp.Expression, exp.Expression]:
        def catalogue(alias: str) -> exp.Table:
            table = exp.to_table("sys.all_objects", alias=alias)
            table.meta["bare"] = True
            return table

        def as_date(text: str) -> exp.Cast:
            return _sql_cast(exp.Literal.string(text), "DATE")

        row_number = exp.Window(
            this=exp.RowNumber(),
            order=exp.Order(expressions=[exp.Ordered(this=exp.Subquery(this=exp.Select(expressions=[exp.Null()])))]),
        )
        numbers = exp.Select(expressions=[exp.alias_(exp.Sub(this=row_number, expression=number(1)), "num")])
        numbers = numbers.from_(catalogue("a")).join(catalogue("b"), join_type="CROSS")
        offset = exp.column("num", "n")
        spine = exp.Select(expressions=[
            exp.alias_(call("DATEADD", exp.var("DAY"), offset.copy(), as_date(s)), "date_key"),
        ]).from_(exp.Subquery(this=numbers, alias=exp.TableAlias(this=exp.to_identifier("n"))))
        spine = spine.where(exp.LTE(this=offset.copy(), expression=call("DATEDIFF", exp.var("DAY"), as_date(s), as_date(e))))
        return exp.column("date_key"), _block(spine, alias="d")


# Row-materialised calendars (hijri, retail_445): the per-date period math is
# either library-computed (hijri) or follows the NRF 4-5-4 week grid
# (retail_445) — neither can be faithfully transpiled to every dialect via
# sqlglot, so the values are computed in Python and emitted as table rows.
# This is the same sanctioned per-dialect carve-out the date-source clauses
# use. A row is ``(date_iso, [int, ...])`` aligned to ``int_columns``.

RowTableRow = tuple[str, list[int | str]]


@dataclass(frozen=True)
class CalendarSelectSource:
    """An expression calendar: one SELECT yielding a row per day, date_key first."""

    select: exp.Select
    cte_prefix: str
    columns: tuple[str, ...]


@dataclass(frozen=True)
class CalendarRowsSource:
    """A row-materialised calendar: Python-computed rows per day."""

    int_columns: tuple[str, ...]
    text_columns: tuple[str, ...]
    rows: tuple[RowTableRow, ...]

    @property
    def columns(self) -> tuple[str, ...]:
        return ("date_key", *self.int_columns, *self.text_columns)


CalendarSource = CalendarSelectSource | CalendarRowsSource


class _RowTableEmitter:
    """Emit DDL for a date_key plus integer/text columns from Python rows.

    Row-materialised calendars use this same interface for their numeric period
    keys and the caption-only ``year_label``. Keeping the text-column extension
    here avoids per-connector label branches in the calendar business logic.

    The class attributes name the dialect's column types and literal forms once;
    ``emit`` (the one-script form) and shared.semantic.calendar_build (the
    create-then-fill form) both use them.
    """

    primary_key: bool = False
    int_type: str = "INT"
    text_type: str = "TEXT"
    not_null: bool = True
    table_format: str | None = None
    #: Rows per INSERT or MERGE source; None means unbounded.
    chunk_size: int | None = None

    @staticmethod
    def literal(value: int | str) -> exp.Expression:
        return _sql_literal(value)

    @staticmethod
    def date_literal(date_iso: str) -> exp.Expression:
        return exp.Literal.string(date_iso)

    @classmethod
    def create(
        cls, table_name: str, int_columns: list[str], text_columns: list[str], connector: str,
        temporary: bool = False,
    ) -> str:
        """The empty table, typed as ``emit`` types it."""
        return _create_table(
            table_name, exp.PrimaryKeyColumnConstraint() if cls.primary_key else None,
            cls.int_type, cls.text_type, list(int_columns), list(text_columns),
            connector=connector, not_null=cls.not_null, table_format=cls.table_format,
            temporary=temporary,
        )

    @classmethod
    def row_tuple(cls, row: RowTableRow) -> exp.Tuple:
        return _row_values_literal(row, cls.literal, cls.date_literal)

    @classmethod
    def source_relation(cls, rows: list[RowTableRow], columns: tuple[str, ...], connector: str) -> str:
        """Render typed rows for the create-then-fill calendar builder."""
        arms = []
        for index, (date_iso, values) in enumerate(rows):
            cells = [_sql_cast(exp.Literal.string(date_iso), "DATE"),
                     *[cls.literal(value) for value in values]]
            if index == 0:
                cells = [exp.Alias(this=cell, alias=fragment(quote_identifier(connector, name)))
                         for cell, name in zip(cells, columns)]
            arms.append(_render(exp.Select(expressions=cells)))
        return "\nUNION ALL\n".join(arms)

    @staticmethod
    def emit(
        table_name: str,
        int_columns: list[str],
        rows: list[RowTableRow],
        text_columns: list[str] | None = None,
        *, connector: str,
    ) -> str:
        raise NotImplementedError


def _sql_literal(value: int | str) -> exp.Expression:
    if isinstance(value, str):
        return exp.Literal.string(value)
    return number(value)


def _row_values_literal(row: RowTableRow, literal=_sql_literal, date_literal=exp.Literal.string) -> exp.Tuple:
    date_iso, values = row
    return exp.Tuple(expressions=[date_literal(date_iso), *[literal(v) for v in values]])


def _spark_literal(value: int | str) -> exp.Expression:
    # Spark escapes a quote with a backslash; a doubled quote is read as two
    # adjacent literals and loses the quote (Bug-12217).
    if isinstance(value, str):
        from shared.connector_qualify import quote_literal
        return fragment(quote_literal("hadoop_spark", value))
    return number(value)


def _bq_date_literal(date_iso: str) -> exp.Expression:
    return typed_literal("DATE", date_iso)


def _column_def(name: str, type_name: str, constraint: exp.Expression | None, connector: str) -> exp.ColumnDef:
    # The type keeps the spelling each dialect's table has always declared.
    kind = exp.DataType(this=exp.DataType.Type.USERDEFINED, kind=type_name)
    constraints = [exp.ColumnConstraint(kind=constraint)] if constraint is not None else None
    return exp.ColumnDef(this=fragment(quote_identifier(connector, name)), kind=kind, constraints=constraints)


def _create_table(
    table_name: str, date_constraint: exp.Expression | None, int_type: str, text_type: str,
    int_columns: list[str], text_columns: list[str], *, connector: str, not_null: bool = True,
    table_format: str | None = None, temporary: bool = False,
) -> str:
    """``CREATE TABLE t (\\n    date_key DATE ...,\\n    ...\\n);\\n``"""
    value_constraint = exp.NotNullColumnConstraint() if not_null else None
    columns = [
        _column_def("date_key", "DATE", date_constraint, connector),
        *[_column_def(c, int_type, value_constraint and value_constraint.copy(), connector) for c in int_columns],
        *[_column_def(c, text_type, value_constraint and value_constraint.copy(), connector) for c in text_columns],
    ]
    create = exp.Create(this=exp.Schema(this=fragment(table_name), expressions=columns), kind="TABLE")
    if table_format:
        create.set("properties", exp.Properties(expressions=[
            exp.FileFormatProperty(this=exp.var(table_format)),
        ]))
    elif temporary:
        create.set("properties", exp.Properties(expressions=[exp.TemporaryProperty()]))
    return _render_lines(create) + ";\n"


def _row_values(rows: list[exp.Tuple], alias: exp.TableAlias | None = None) -> exp.Values:
    values = exp.Values(expressions=rows, alias=alias)
    values.meta["row_lines"] = True
    return values


def _insert_rows(table_name: str, columns: list[str], rows: list[exp.Tuple], connector: str) -> str:
    """``INSERT INTO t (cols) VALUES\\n    (row),\\n    (row);\\n``"""
    target = exp.Schema(this=fragment(table_name), expressions=[fragment(quote_identifier(connector, c)) for c in columns])
    return _render(exp.Insert(this=target, expression=_row_values(rows))) + ";\n"


def _chunks(rows: list[RowTableRow], size: int) -> list[list[RowTableRow]]:
    return [rows[start:start + size] for start in range(0, len(rows), size)]


class _PgRowTableEmitter(_RowTableEmitter):
    primary_key = True

    @classmethod
    def emit(
        cls,
        table_name: str,
        int_columns: list[str],
        rows: list[RowTableRow],
        text_columns: list[str] | None = None,
        *, connector: str,
    ) -> str:
        text_columns = text_columns or []
        col_list = ["date_key", *int_columns, *text_columns]
        return (
            cls.create(table_name, int_columns, text_columns, connector)
            + _insert_rows(table_name, col_list, [cls.row_tuple(r) for r in rows], connector)
        )


# F-016-04: the previous BigQuery row emitter wrote one ``SELECT ... UNION ALL``
# arm per day into a single monolithic ``CREATE TABLE AS`` statement. Over a
# 100-year retail range that produced a ~4.8 MB statement (36,524 arms) that is
# slow to parse and can be rejected by the connector's statement-size limit.
# Like the T-SQL and Snowflake emitters, we now CREATE the table with an
# explicit schema and load rows with bounded, chunked ``INSERT ... VALUES``
# statements so no single statement grows without bound. BigQuery's documented
# ceiling is 10,000 rows per VALUES; a conservative chunk keeps each statement
# well under the query-length limit while preserving every row (no gaps, no
# duplicates).
_BQ_MAX_VALUES_ROWS = 1_000


class _BqRowTableEmitter(_RowTableEmitter):
    int_type = "INT64"
    text_type = "STRING"
    chunk_size = _BQ_MAX_VALUES_ROWS

    @staticmethod
    def date_literal(date_iso: str) -> exp.Expression:
        return _bq_date_literal(date_iso)

    @classmethod
    def emit(
        cls,
        table_name: str,
        int_columns: list[str],
        rows: list[RowTableRow],
        text_columns: list[str] | None = None,
        *, connector: str,
    ) -> str:
        text_columns = text_columns or []
        col_list = ["date_key", *int_columns, *text_columns]
        parts = [cls.create(table_name, int_columns, text_columns, connector)]
        for chunk in _chunks(rows, cls.chunk_size):
            parts.append(_insert_rows(table_name, col_list, [cls.row_tuple(r) for r in chunk], connector))
        return "".join(parts)


# F-016-09: Spark row-materialised calendars must not emit one unbounded
# ``VALUES`` clause. Row-materialised types (iso_week, retail_445, hijri) allow
# up to MAX_ROW_MATERIALISED_DAYS (~150 years) of rows; a single monolithic
# VALUES over that range can exceed the driver/parser statement-size limit and
# fail auto-create. Chunk the rows like the BigQuery / T-SQL / Snowflake
# emitters: the first chunk creates the table via ``CREATE TABLE ... AS SELECT
# ... FROM VALUES``; each later chunk appends via ``INSERT INTO ... SELECT ...
# FROM VALUES``. Every chunk keeps the Bug-7207 ``TO_DATE`` cast so date_key is
# typed DATE, not STRING.
_SPARK_MAX_VALUES_ROWS = 1_000


class _SparkRowTableEmitter(_RowTableEmitter):
    #: Hive/Spark Thrift tables are written as parquet. Databricks uses its
    #: default table format (Delta), which Unity Catalog requires.
    table_format: str | None = "parquet"
    text_type = "STRING"
    not_null = False
    chunk_size = _SPARK_MAX_VALUES_ROWS

    @staticmethod
    def literal(value: int | str) -> exp.Expression:
        return _spark_literal(value)

    @classmethod
    def source_relation(cls, rows: list[RowTableRow], columns: tuple[str, ...], connector: str) -> str:
        # Reuse the VALUES form from the one-script emitter. A UNION ALL arm
        # per day overflows Spark's recursive set-operation parser.
        select_cols = [
            exp.Alias(this=call("TO_DATE", fragment(quote_identifier(connector, "date_key"))),
                      alias=fragment(quote_identifier(connector, "date_key"))),
            *[fragment(quote_identifier(connector, name)) for name in columns[1:]],
        ]
        alias = exp.TableAlias(
            this=exp.to_identifier("t"),
            columns=[fragment(quote_identifier(connector, name)) for name in columns],
        )
        values = _row_values([cls.row_tuple(row) for row in rows], alias)
        return _render(exp.Select(expressions=select_cols).from_(values))

    @classmethod
    def emit(
        cls,
        table_name: str,
        int_columns: list[str],
        rows: list[RowTableRow],
        text_columns: list[str] | None = None,
        *, connector: str,
    ) -> str:
        text_columns = text_columns or []
        col_list = ["date_key", *int_columns, *text_columns]

        parts: list[str] = []
        for index, chunk in enumerate(_chunks(rows, _SPARK_MAX_VALUES_ROWS)):
            select = fragment(cls.source_relation(chunk, tuple(col_list), connector))
            if index == 0:
                statement = exp.Create(this=fragment(table_name), kind="TABLE", expression=select)
                if cls.table_format:
                    statement.set("properties", exp.Properties(expressions=[
                        exp.FileFormatProperty(this=exp.var(cls.table_format)),
                    ]))
            else:
                statement = exp.Insert(this=fragment(table_name), expression=select)
            parts.append(_render_lines(statement) + ";\n")
        return "".join(parts)


class _DatabricksRowTableEmitter(_SparkRowTableEmitter):
    table_format = None


# Bug-7619: T-SQL limits VALUES clauses to 1000 rows. Row-materialised
# calendars (iso_week, retail_445, hijri) over multi-year date ranges easily
# exceed this. This emitter batches the INSERT into chunks of at most
# _TSQL_MAX_VALUES_ROWS rows each, emitting one INSERT statement per chunk.
# Bug-7768: Snowflake caps VALUES clauses at 16,384 rows. Redshift and
# PostgreSQL have no practical VALUES row limit for these volumes.
_TSQL_MAX_VALUES_ROWS = 999
_SNOWFLAKE_MAX_VALUES_ROWS = 16_384


def _batched_rows_ddl(
    emitter: "type[_RowTableEmitter]", table_name: str, int_columns: list[str],
    rows: list[RowTableRow], text_columns: list[str] | None, connector: str,
) -> str:
    """CREATE TABLE with a DATE primary key, then one INSERT per row chunk."""
    text_columns = text_columns or []
    col_list = ["date_key", *int_columns, *text_columns]
    parts = [emitter.create(table_name, int_columns, text_columns, connector)]
    for chunk in _chunks(rows, emitter.chunk_size):
        parts.append(_insert_rows(table_name, col_list, [emitter.row_tuple(r) for r in chunk], connector))
    return "".join(parts)


class _SqlServerRowTableEmitter(_RowTableEmitter):
    """Emit CREATE TABLE + batched INSERT statements for SQL Server.

    T-SQL restricts a single ``INSERT ... VALUES`` to at most 1000 rows. For
    multi-year calendar date ranges the row count regularly exceeds this limit,
    so the emitter splits rows into chunks of ``_TSQL_MAX_VALUES_ROWS`` and
    emits one INSERT per chunk. This guarantees valid T-SQL regardless of the
    date range size while keeping every row present (no gaps, no duplicates).
    """

    primary_key = True
    text_type = "VARCHAR(255)"
    chunk_size = _TSQL_MAX_VALUES_ROWS

    @classmethod
    def emit(
        cls,
        table_name: str,
        int_columns: list[str],
        rows: list[RowTableRow],
        text_columns: list[str] | None = None,
        *, connector: str,
    ) -> str:
        return _batched_rows_ddl(cls, table_name, int_columns, rows, text_columns, connector)


# Bug-7768: Snowflake caps a single VALUES clause at 16,384 rows. For 45+
# year calendar date ranges (16,000+ days) the row count can exceed this
# limit. This emitter uses the same batched-INSERT approach as the T-SQL
# emitter but with a 16,384-row threshold.
class _SnowflakeRowTableEmitter(_RowTableEmitter):
    """Emit CREATE TABLE + batched INSERT statements for Snowflake.

    Snowflake restricts a single ``INSERT ... VALUES`` to at most 16,384 rows.
    For very wide date ranges the emitter splits rows into chunks and emits
    one INSERT per chunk, identical in structure to the T-SQL batching.
    """

    primary_key = True
    text_type = "VARCHAR(255)"
    chunk_size = _SNOWFLAKE_MAX_VALUES_ROWS

    @classmethod
    def emit(
        cls,
        table_name: str,
        int_columns: list[str],
        rows: list[RowTableRow],
        text_columns: list[str] | None = None,
        *, connector: str,
    ) -> str:
        return _batched_rows_ddl(cls, table_name, int_columns, rows, text_columns, connector)


class _SqlServerDialectConfig(_DialectConfig):
    """SQL Server uses ``SELECT ... INTO`` instead of ``CREATE TABLE ... AS SELECT``.

    T-SQL does not support the ANSI ``CREATE TABLE t AS SELECT ...`` form.
    The equivalent is ``SELECT columns INTO t FROM source``.  This subclass
    overrides ``ddl_wrapper`` to set the SELECT's ``INTO <table>`` clause,
    which renders between the column list and the ``FROM`` clause.
    """

    def ddl_wrapper(
        self,
        table_name: str,
        select: exp.Select,
        pk_col: str | None = "date_key",
        cte_prefix: str = "",
    ) -> str:
        select = select.copy()
        select.set("into", exp.Into(this=fragment(table_name)))
        has_key = bool(pk_col and self.supports_pk)
        if has_key:
            # SELECT ... INTO makes a computed column nullable, and SQL Server
            # refuses a primary key on a nullable column (error 8111). ISNULL
            # with a constant replacement makes SELECT ... INTO declare the
            # column NOT NULL. The key is DATEADD over the spine, never NULL,
            # so the replacement never applies. ALTER COLUMN ... NOT NULL would
            # need a statement the source statement verifier cannot parse.
            quoted_key = quote_identifier(self.connector_name, pk_col)
            key = next((p for p in select.expressions if p.alias_or_name in (pk_col, quoted_key)), None)
            if not isinstance(key, exp.Alias):
                raise ValueError(f"sqlserver: the calendar key {pk_col!r} must be a named projection")
            key.set("this", call("ISNULL", key.this.copy(), _sql_cast(exp.Literal.string("0001-01-01"), "DATE")))
        # cte_prefix is empty for SQL Server (its numbers spine is a FROM-clause
        # subquery, not a top-level CTE); accepted for signature parity.
        ddl = cte_prefix + _render_lines(select) + ";\n"
        if has_key:
            ddl += _render(_add_primary_key(table_name, pk_col, self.connector_name)) + ";\n"
        return ddl

    def iso_week_sql(self, date_node: exp.Expression, dialect: str) -> str:
        # Bug-6568: sqlglot renders the ISOWEEK extract unit as
        # ``DATEPART(ISOWEEK, …)``, which T-SQL rejects — SQL Server's ISO week
        # datepart token is ``ISO_WEEK``. Emit the native form directly (CAST for
        # parity with the sibling ::int columns).
        return _render(_int(call("DATEPART", exp.var("ISO_WEEK"), date_node.copy())))

    def iso_week_expr(self, date_alias: str, dialect: str) -> str:
        return self.iso_week_sql(fragment(date_alias), dialect)


# Bug-12154: Redshift gets no ALTER TABLE ADD PRIMARY KEY. CREATE TABLE AS makes
# every column nullable, Redshift refuses a key on a nullable column and cannot
# alter a column to NOT NULL; its keys are informational only (not enforced),
# as on BigQuery and Snowflake.
_DIALECT_CONFIGS: dict[str, _DialectConfig] = {
    "postgresql": _DialectConfig(None, True, _PgDateSource, _PgRowTableEmitter, connector_name="postgresql", fill_strategy="upsert"),
    # Redshift's day spine is a top-level recursive CTE, which cannot sit inside
    # MERGE ... USING, so its fill deletes then inserts.
    "redshift": _DialectConfig(None, False, _RedshiftDateSource, _PgRowTableEmitter, connector_name="redshift", fill_strategy="replace"),
    "bigquery": _DialectConfig(None, False, _BqDateSource, _BqRowTableEmitter, connector_name="bigquery", iso_week_unit="ISOWEEK"),
    # Plain parquet tables support neither MERGE nor DELETE.
    "hadoop_spark": _DialectConfig("parquet", False, _SparkDateSource, _SparkRowTableEmitter, connector_name="hadoop_spark", fill_strategy="overwrite"),
    "databricks": _DialectConfig(None, False, _SparkDateSource, _DatabricksRowTableEmitter, connector_name="databricks"),
    "snowflake": _DialectConfig(None, False, _SnowflakeDateSource, _SnowflakeRowTableEmitter, connector_name="snowflake", iso_week_unit="ISOWEEK"),
    "sqlserver": _SqlServerDialectConfig(None, True, _SqlServerDateSource, _SqlServerRowTableEmitter, connector_name="sqlserver"),
}


def _get_dialect_config(dialect: str) -> _DialectConfig:
    config = _DIALECT_CONFIGS.get(dialect)
    if not config:
        raise ValueError(f"Unsupported dialect: {dialect}")
    return config


def _date_source(dialect: str, start: date, end: date) -> tuple[exp.Expression, exp.Expression, str]:
    """Return ``(date_node, from_item, cte_prefix)`` for *dialect*.

    ``cte_prefix`` is a top-level ``WITH`` clause (empty unless the dialect's
    day spine is a recursive CTE — Redshift, F-016-06).
    """
    s, e = start.isoformat(), end.isoformat()
    fn = _get_dialect_config(dialect).date_source_fn
    date_node, from_item = fn.generate(s, e)
    return date_node, from_item, fn.cte(s, e)


def _ddl_wrapper(
    dialect: str,
    table_name: str,
    select: exp.Select,
    pk_col: str | None = "date_key",
    cte_prefix: str = "",
) -> str:
    return _get_dialect_config(dialect).ddl_wrapper(
        table_name, select, pk_col, cte_prefix
    )


def _calendar_select(
    dialect: str, date_node: exp.Expression, from_item: exp.Expression,
    columns: list[tuple[exp.Expression | str, str]],
) -> exp.Select:
    """The CTAS SELECT: the date key, then each period column in the target dialect.

    A column given as a node is canonical PostgreSQL and is rendered in the
    target dialect; a string is already target-dialect SQL.
    """
    rendered = [(_render(date_node), "date_key")] + [
        (expr if isinstance(expr, str) else _transpile(expr, dialect), alias) for expr, alias in columns
    ]
    connector = _get_dialect_config(dialect).connector_name
    return exp.Select(expressions=[
        exp.Alias(this=fragment(sql), alias=fragment(quote_identifier(connector, alias)))
        for sql, alias in rendered
    ]).from_(from_item)


# F-016-04: preflight row budget for ROW-MATERIALISED calendars (iso_week /
# retail_445 / hijri). Even with batched INSERTs, a runaway date range would
# emit thousands of statements and load millions of rows. Expression-capable
# DDL calendars (standard / fiscal / thai_buddhist) are a single CTAS and are
# not bounded here. ~150 years of daily rows is a generous ceiling for a real
# analytics calendar while refusing an accidental millennia-wide range.
#
# NOTE: ``iso_week`` is in EXPRESSION_CAPABLE_CALENDAR_TYPES for the QUERY-TIME
# path but its DDL is ROW-MATERIALISED (``_emit_iso_week`` computes ISO parts in
# Python because ISO date-part value semantics differ across dialects). The row
# budget must therefore key on the DDL-materialisation shape (the emitters that
# build a per-day ``rows`` list), NOT on EXPRESSION_CAPABLE_CALENDAR_TYPES —
# otherwise iso_week would slip the budget and emit ~146k INSERTs over a
# millennia-wide range.
ROW_MATERIALISED_CALENDAR_TYPES: frozenset[str] = frozenset({
    "iso_week", "retail_445", "hijri",
})
MAX_ROW_MATERIALISED_DAYS = 55_000


def emit_calendar_ddl(
    dialect: str,
    table_name: str,
    start_date: date,
    end_date: date,
    fiscal_year_start_month: int = 1,
    calendar_type: str = "standard",
    year_label_format: str = DEFAULT_FISCAL_YEAR_LABEL_FORMAT,
    *,
    replace_existing: bool = True,
    retail_week_pattern: str = DEFAULT_RETAIL_WEEK_PATTERN,
) -> str:
    """Emit a rebuild script, or fail-if-exists creation without any DROP."""
    source = calendar_source(
        dialect, start_date, end_date,
        fiscal_year_start_month=fiscal_year_start_month,
        calendar_type=calendar_type,
        year_label_format=year_label_format, retail_week_pattern=retail_week_pattern,
    )
    # Bug-7206: quote identifiers for ALL dialects, not just BigQuery.
    # Prevents SQL injection via table names containing semicolons or other
    # SQL metacharacters (e.g. "cal; DELETE FROM sales.orders; --").
    table_name = quote_table_ref(_get_dialect_config(dialect).connector_name, table_name)
    ddl = _render_source(dialect, table_name, source)
    if replace_existing:
        ddl = _render(exp.Drop(this=fragment(table_name), kind="TABLE", exists=True)) + ";\n" + ddl
    return ddl


def calendar_source(
    dialect: str,
    start_date: date,
    end_date: date,
    fiscal_year_start_month: int = 1,
    calendar_type: str = "standard",
    year_label_format: str = DEFAULT_FISCAL_YEAR_LABEL_FORMAT,
    *,
    retail_week_pattern: str = DEFAULT_RETAIL_WEEK_PATTERN,
    allow_single_day: bool = False,
) -> CalendarSource:
    """Validate a calendar request and return its per-day row source.

    ``emit_calendar_ddl`` renders it as one script; shared.semantic.calendar_build
    renders it as an empty table plus an idempotent fill (Bug-13236).
    """
    if end_date < start_date or (end_date == start_date and not allow_single_day):
        raise ValueError("end_date must be on or after start_date" if allow_single_day
                         else "end_date must be after start_date")
    if calendar_type not in CALENDAR_TYPES:
        raise ValueError(f"Unsupported calendar_type: {calendar_type}")
    # Validate even for ISO/Thai/Hijri calls. A caller cannot accidentally
    # persist a setting value that this emitter would silently ignore.
    year_label_format = extract_fiscal_year_label_format(year_label_format)

    # F-016-04: bound row-materialised calendar generation up front so a valid
    # but enormous range fails loud with an actionable message instead of
    # producing an oversized, slow-loading DDL payload. Keyed on the DDL
    # row-materialisation shape (iso_week is expression-capable at query time
    # but row-materialised in DDL — see ROW_MATERIALISED_CALENDAR_TYPES).
    if calendar_type in ROW_MATERIALISED_CALENDAR_TYPES:
        span_days = (end_date - start_date).days + 1
        if span_days > MAX_ROW_MATERIALISED_DAYS:
            raise ValueError(
                f"Calendar type {calendar_type!r} is row-materialised and the "
                f"requested range spans {span_days} days, exceeding the "
                f"{MAX_ROW_MATERIALISED_DAYS}-day limit "
                f"(~{MAX_ROW_MATERIALISED_DAYS // 365} years). Narrow the "
                "date range."
            )

    if calendar_type in ("standard", "fiscal"):
        if not 1 <= fiscal_year_start_month <= 12:
            raise ValueError("fiscal_year_start_month must be between 1 and 12")
        fys = fiscal_year_start_month if calendar_type == "fiscal" else 1
    else:
        fys = 1

    _get_dialect_config(dialect)
    if calendar_type in ("standard", "fiscal"):
        return _standard_source(
            dialect, start_date, end_date, fys, year_label_format=year_label_format,
            include_fiscal_period=calendar_type == "fiscal",
        )
    if calendar_type == "retail_445":
        return _retail_445_source(
            start_date, end_date, year_label_format=year_label_format, retail_week_pattern=retail_week_pattern,
        )
    if calendar_type == "iso_week":
        return _iso_week_source(start_date, end_date)
    if calendar_type == "thai_buddhist":
        return _thai_buddhist_source(dialect, start_date, end_date)
    return _hijri_source(start_date, end_date)


def _year_label_pg(year: Callable[[], exp.Expression], format_token: str, *, spans_years: bool) -> exp.Expression:
    """Return one canonical PostgreSQL caption expression for the year built by ``year``."""
    token = extract_fiscal_year_label_format(format_token)

    def year_text() -> exp.Cast:
        return _sql_cast(paren(year()), "TEXT")

    def next_year_text() -> exp.Cast:
        return _sql_cast(paren(exp.Add(this=paren(year()), expression=number(1))), "TEXT")

    def concat(*parts: exp.Expression) -> exp.Concat:
        return exp.Concat(expressions=list(parts), safe=True, coalesce=True)

    def right2(node: exp.Expression) -> exp.Right:
        return exp.Right(this=node, expression=number(2))

    dash, fy = exp.Literal.string("-"), exp.Literal.string("FY")
    if not spans_years or token == "start_year":
        return year_text()
    if token == "span_short":
        return concat(year_text(), dash, right2(next_year_text()))
    if token == "span_long":
        return concat(year_text(), dash, next_year_text())
    if token == "span_fy":
        return concat(fy, right2(year_text()), dash.copy(), right2(next_year_text()))
    if token == "end_year":
        return concat(fy, next_year_text())
    raise ValueError(f"Unsupported fiscal year label format: {token!r}")


def _fiscal_month_offset(month: exp.Expression, fys: int, *, as_function: bool = False) -> exp.Expression:
    """Months since the fiscal year started, zero based."""
    shifted = exp.Add(this=exp.Sub(this=month, expression=number(fys)), expression=number(12))
    if as_function:
        return call("MOD", shifted, number(12))
    return paren(exp.Mod(this=paren(shifted), expression=number(12)))


def fiscal_period_number(
    month: exp.Expression, fiscal_start: int, *, as_function: bool = False,
) -> exp.Add:
    """One-based fiscal period for a Gregorian month."""
    return exp.Add(this=_fiscal_month_offset(month, fiscal_start, as_function=as_function), expression=number(1))


def _period_columns(date_node: exp.Expression, fys: int) -> dict[str, Callable[[], exp.Expression]]:
    """Canonical PostgreSQL builders for the year / half / quarter / month / day keys."""

    def part(unit: str) -> exp.Cast:
        return _int(_extract(unit, date_node))

    def calendar_half() -> exp.Case:
        return case_when(exp.LTE(this=_extract("MONTH", date_node), expression=number(6)), number(1), number(2))

    def calendar_year() -> exp.Cast:
        return part("YEAR")

    def calendar_quarter() -> exp.Cast:
        return part("QUARTER")

    if fys == 1:
        year = calendar_year
        half = calendar_half
        quarter = calendar_quarter
    else:
        # Bug-9207 / parity: the fiscal year_no is a month-conditional CASE, NOT a
        # naive Gregorian EXTRACT(YEAR) (plus a fixed offset). It uses the
        # START-year label convention (the fiscal year is named by the calendar
        # year in which it BEGINS). This expression MUST use the SAME start-year
        # boundary math (month >= fys ? year : year - 1) as the query-time
        # fiscal-year expression in shared/semantic/time_variants_sql.py
        # (_extract_period, "year"/"month_year" keys) — the rendered strings differ
        # (this path adds INT casts and is rendered per dialect; the query-time
        # path is not), but the boundary must match so DDL-materialised
        # calendar/aggregate rows and query-time period boundaries bucket the same
        # rows into the same year. Flipping to an END-year label here without
        # changing the query path would silently produce mismatched (wrong) numbers
        # on the join. Which label convention to expose is a product decision.
        def year() -> exp.Case:
            starts_this_year = exp.GTE(this=part("MONTH"), expression=number(fys))
            return case_when(starts_this_year, part("YEAR"), exp.Sub(this=part("YEAR"), expression=number(1)))

        def half() -> exp.Case:
            first_half = exp.LT(this=_fiscal_month_offset(part("MONTH"), fys), expression=number(6))
            return case_when(first_half, number(1), number(2))

        def quarter() -> exp.Cast:
            thirds = exp.Div(this=_fiscal_month_offset(part("MONTH"), fys), expression=number("3.0"), typed=True, safe=False)
            return _int(paren(exp.Add(this=exp.Floor(this=thirds), expression=number(1))))

    # Keep the Gregorian month available independently of the fiscal period.
    return {
        "year": year, "half": half, "quarter": quarter,
        "month": lambda: part("MONTH"), "day": lambda: part("DAY"),
        "fiscal_period": lambda: fiscal_period_number(part("MONTH"), fys),
    }


def fiscal_calendar_level_keys(date_node: exp.Expression, fiscal_start: int) -> dict[str, exp.Expression]:
    """Integer fiscal hierarchy keys by calendar mapping slot."""
    period = _period_columns(date_node, fiscal_start)
    return {
        "year_column": period["year"](),
        "half_column": period["half"](),
        "quarter_column": period["quarter"](),
        "month_column": period["fiscal_period"](),
        "day_column": period["day"](),
    }


def _render_source(dialect: str, table_name: str, source: CalendarSource) -> str:
    """The one-script form: CREATE TABLE AS / SELECT INTO, or CREATE then INSERT rows."""
    if isinstance(source, CalendarSelectSource):
        return _ddl_wrapper(dialect, table_name, source.select, cte_prefix=source.cte_prefix)
    config = _get_dialect_config(dialect)
    return config.row_table_emitter.emit(
        table_name, list(source.int_columns), list(source.rows),
        text_columns=list(source.text_columns) or None, connector=config.connector_name,
    )


def _select_source(
    dialect: str, date_node: exp.Expression, from_item: exp.Expression, cte_prefix: str,
    columns: list[tuple[exp.Expression | str, str]],
) -> CalendarSelectSource:
    return CalendarSelectSource(
        select=_calendar_select(dialect, date_node, from_item, columns),
        cte_prefix=cte_prefix,
        columns=("date_key", *[alias for _expr, alias in columns]),
    )


def _emit_standard(
    dialect: str,
    table_name: str,
    start: date,
    end: date,
    fys: int,
    *,
    year_label_format: str = DEFAULT_FISCAL_YEAR_LABEL_FORMAT,
) -> str:
    return _render_source(dialect, table_name, _standard_source(
        dialect, start, end, fys, year_label_format=year_label_format,
    ))


def _iso_year_sql(dialect: str, date_node: exp.Expression, week_sql: str) -> str:
    month = _extract("MONTH", date_node)
    year = _int(_extract("YEAR", date_node))
    week = fragment(week_sql)
    december_week_one = exp.and_(exp.EQ(this=month.copy(), expression=number(12)),
                                 exp.EQ(this=week.copy(), expression=number(1)))
    january_last_week = exp.and_(exp.EQ(this=month, expression=number(1)),
                                 exp.GTE(this=week, expression=number(52)))
    adjustment = exp.Case(
        ifs=[exp.If(this=december_week_one, true=number(1)),
             exp.If(this=january_last_week, true=number(-1))],
        default=number(0),
    )
    return _transpile(exp.Add(this=year, expression=adjustment), dialect)


def _standard_source(
    dialect: str,
    start: date,
    end: date,
    fys: int,
    *,
    year_label_format: str = DEFAULT_FISCAL_YEAR_LABEL_FORMAT,
    include_fiscal_period: bool = False,
) -> CalendarSelectSource:
    date_node, from_item, cte_prefix = _date_source(dialect, start, end)
    period = _period_columns(date_node, fys)
    config = _get_dialect_config(dialect)
    week_sql = config.iso_week_sql(date_node, dialect)
    columns = [
        (period["year"](), "year_no"),
        (_year_label_pg(period["year"], year_label_format, spans_years=fys != 1), "year_label"),
        (period["half"](), "half_no"),
        (period["quarter"](), "quarter_no"),
        (period["month"](), "month_no"),
        # Bug-6568: dialect-aware ISO week (non-ISO EXTRACT(WEEK) on BigQuery).
        (week_sql, "week_no"),
        (_iso_year_sql(dialect, date_node, week_sql), "iso_year"),
        (period["day"](), "day_no"),
    ]
    if include_fiscal_period:
        columns.append((period["fiscal_period"](), FISCAL_PERIOD_COLUMN))
    return _select_source(dialect, date_node, from_item, cte_prefix, columns)


def _emit_iso_week(
    dialect: str, table_name: str, start: date, end: date, _fys: int
) -> str:
    return _render_source(dialect, table_name, _iso_week_source(start, end))


def _iso_week_source(start: date, end: date) -> CalendarRowsSource:
    """ISO 8601 week calendar -- iso_year, iso_week, iso_day_of_week.

    Bug-6240 / F-016-25: ISO date parts (ISOYEAR, ISODOW) have incompatible
    value semantics across SQL dialects -- ISODOW is 1=Mon..7=Sun in
    PostgreSQL but BigQuery DAYOFWEEK is 1=Sun..7=Sat, and Snowflake /
    SQL Server lack ISOYEAR entirely.  sqlglot DATE_PART_MAPPING can
    rename parts but cannot adjust value ranges, so transpilation alone
    cannot produce correct materialised ISO day-of-week values on all
    dialects.

    To guarantee correct ISO 8601 values on every dialect, the columns
    are computed in Python via ``date.isocalendar()`` and materialised as
    row data -- the same sanctioned approach used for retail_445 and hijri
    calendars whose period math also cannot be faithfully transpiled.

    iso_week remains in EXPRESSION_CAPABLE_CALENDAR_TYPES because the
    query-time path (time_variants_sql.py) handles ISO date parts
    correctly with proper dialect mappings for equality-based operations
    (PARTITION BY / GROUP BY).  The DDL emitter and the query-time path
    are independent concerns; see the EXPRESSION_CAPABLE_CALENDAR_TYPES
    comment block.
    """
    from datetime import timedelta

    rows: list[RowTableRow] = []
    for offset in range((end - start).days + 1):
        current = start + timedelta(days=offset)
        iso_year, iso_week_no, iso_dow = current.isocalendar()
        rows.append((current.isoformat(), [iso_year, iso_week_no, iso_dow]))

    return CalendarRowsSource(("iso_year", "iso_week", "iso_day_of_week"), (), tuple(rows))


# NRF 4-5-4 retail calendar columns (in emit order, after date_key).
_RETAIL_445_INT_COLUMNS = ["retail_year", "retail_quarter", "retail_period", "retail_week"]
_RETAIL_445_TEXT_COLUMNS = ["year_label"]


def _nrf_year_start(cal_year: int) -> date:
    """First day (a Sunday) of the NRF retail year whose anchor is *cal_year*.

    NRF rule: the retail year starts on the Sunday nearest to 1 February. The
    nearest Sunday to Feb 1 is at most three days either side: if Feb 1 falls
    Sun-Wed (DOW 0-3) the retail year started on the preceding Sunday; if it
    falls Thu-Sat (DOW 4-6) it starts on the following Sunday.
    """
    from datetime import timedelta

    anchor = date(cal_year, 2, 1)
    # Python weekday(): Mon=0..Sun=6. Convert to ISO/Postgres DOW Sun=0..Sat=6.
    dow = (anchor.weekday() + 1) % 7
    delta = dow if dow <= 3 else dow - 7
    return anchor - timedelta(days=delta)


def nrf_retail_445_fields(d: date, pattern: str = DEFAULT_RETAIL_WEEK_PATTERN) -> tuple[int, int, int, int]:
    """Return (retail_year, retail_quarter, retail_period, retail_week) for *d*
    under the selected retail week pattern.

    * retail_year — the NRF year whose Sunday-nearest-Feb-1 start covers *d*.
    * retail_week — 1-based week within the retail year (1..52, or 53 in a
      53-week year).
    * retail_period — 1..12. A 53rd week extends the final period
      (period 12) of Q4 rather than creating a spurious 13th period.
    * retail_quarter — 1..4 (periods 1-3 → Q1, 4-6 → Q2, 7-9 → Q3, 10-12 → Q4).
    """
    cal_year = d.year
    start = _nrf_year_start(cal_year)
    if d >= start:
        retail_year = cal_year
        year_start = start
    else:
        retail_year = cal_year - 1
        year_start = _nrf_year_start(cal_year - 1)

    days_into = (d - year_start).days
    week = days_into // 7 + 1  # 1-based week within the retail year

    quarter_idx = min((week - 1) // 13, 3)  # 0..3
    week_in_quarter = (week - 1) - quarter_idx * 13  # 0..12 (or more in week 53)
    try:
        first, second = RETAIL_WEEK_PATTERNS[pattern]
    except KeyError as exc:
        raise ValueError(f"Retail week pattern must be one of {', '.join(RETAIL_WEEK_PATTERNS)}.") from exc
    if week_in_quarter < first:
        period_in_quarter = 1
    elif week_in_quarter < first + second:
        period_in_quarter = 2
    else:
        period_in_quarter = 3
    period = quarter_idx * 3 + period_in_quarter
    return retail_year, quarter_idx + 1, period, week


def _emit_retail_445(
    dialect: str,
    table_name: str,
    start: date,
    end: date,
    _fys: int,
    *,
    year_label_format: str = DEFAULT_FISCAL_YEAR_LABEL_FORMAT,
) -> str:
    return _render_source(dialect, table_name, _retail_445_source(
        start, end, year_label_format=year_label_format,
    ))


def _retail_445_source(
    start: date, end: date, *, year_label_format: str = DEFAULT_FISCAL_YEAR_LABEL_FORMAT,
    retail_week_pattern: str = DEFAULT_RETAIL_WEEK_PATTERN,
) -> CalendarRowsSource:
    """NRF 4-5-4 retail calendar.

    The NRF week/period grid (Sunday-nearest-Feb-1 year anchor, 4-5-4 week
    periods, 52/53-week years) cannot be derived from the Gregorian date with
    arithmetic that transpiles faithfully across every dialect, so the values
    are computed in Python and materialised as table rows — the same approach
    the Hijri calendar uses (F-016-05).
    """
    from datetime import timedelta

    rows: list[RowTableRow] = []
    for offset in range((end - start).days + 1):
        current = start + timedelta(days=offset)
        ry, rq, rp, rw = nrf_retail_445_fields(current, retail_week_pattern)
        rows.append(
            (
                current.isoformat(),
                [
                    ry,
                    rq,
                    rp,
                    rw,
                    render_fiscal_year_label(ry, year_label_format, spans_years=True),
                ],
            )
        )

    return CalendarRowsSource(
        tuple(_RETAIL_445_INT_COLUMNS), tuple(_RETAIL_445_TEXT_COLUMNS), tuple(rows),
    )


def _emit_thai_buddhist(
    dialect: str, table_name: str, start: date, end: date, _fys: int
) -> str:
    return _render_source(dialect, table_name, _thai_buddhist_source(dialect, start, end))


def _thai_buddhist_source(dialect: str, start: date, end: date) -> CalendarSelectSource:
    date_node, from_item, cte_prefix = _date_source(dialect, start, end)
    period = _period_columns(date_node, 1)

    # Bug-9207: thai_year is the Buddhist-Era year = Gregorian year + 543, applied
    # to the calendar YEAR (not month/day). The Thai civil calendar's new year is
    # Jan 1 (since B.E. 2484 / 1941 CE), so the +543 offset holds for the whole
    # Gregorian year for every modern date. Pre-1941 dates (April-1 year start,
    # +542 for Jan-Mar) are outside the supported analytics range and are
    # deliberately not special-cased.
    thai_year = paren(exp.Add(this=period["year"](), expression=number(543)))
    week_sql = _get_dialect_config(dialect).iso_week_sql(date_node, dialect)
    columns = [
        (thai_year, "thai_year"),
        (period["half"](), "half_no"),
        (period["quarter"](), "quarter_no"),
        (period["month"](), "month_no"),
        # Bug-6568: dialect-aware ISO week (non-ISO EXTRACT(WEEK) on BigQuery).
        (week_sql, "week_no"),
        (_iso_year_sql(dialect, date_node, week_sql), "iso_year"),
        (period["day"](), "day_no"),
    ]
    return _select_source(dialect, date_node, from_item, cte_prefix, columns)


def _emit_hijri(
    dialect: str, table_name: str, start: date, end: date, _fys: int
) -> str:
    return _render_source(dialect, table_name, _hijri_source(start, end))


def _hijri_source(start: date, end: date) -> CalendarRowsSource:
    """Hijri calendar — requires hijri-converter package.

    Since SQL dialects don't natively support Hijri dates, we generate
    the data in Python and emit INSERT statements.
    """
    try:
        from hijri_converter import Gregorian
    except ImportError:
        raise ValueError(
            "Hijri calendar requires the 'hijri-converter' package. "
            "Install it with: pip install hijri-converter"
        )

    from datetime import timedelta
    rows: list[RowTableRow] = []
    for offset in range((end - start).days + 1):
        current = start + timedelta(days=offset)
        try:
            hijri = Gregorian(current.year, current.month, current.day).to_hijri()
        except OverflowError as exc:
            raise ValueError(
                f"The date {current.isoformat()} is outside the supported Hijri conversion range. "
                "Choose dates within the supported Umm al-Qura calendar."
            ) from exc
        rows.append((current.isoformat(), [hijri.year, hijri.month, hijri.day]))

    return CalendarRowsSource(("hijri_year", "hijri_month", "hijri_day"), (), tuple(rows))
