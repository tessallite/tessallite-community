"""Calendar builds as an empty table plus an idempotent fill (Bug-13236).

Owner 2026-11-07: build the calendar table in two steps, DDL then DML, and
"use upsert or merge , or delete then insert for harden the ipempotency
whenever supported". The DDL creates the empty table with the types the
one-script form (``emit_calendar_ddl``) gives it; the DML writes every day of
the requested range keyed on ``date_key`` and removes days outside it, so
running the fill again, after a kill or a retry, converges on the same rows.

The fill statement comes from the dialect's ``fill_strategy``:

- ``merge``: ``MERGE ... ON date_key`` (one atomic statement per source chunk);
- ``upsert``: ``INSERT ... ON CONFLICT (date_key) DO UPDATE`` (PostgreSQL);
- ``replace``: ``DELETE`` every row, then ``INSERT`` (Redshift);
- ``overwrite``: ``INSERT OVERWRITE`` (Hive/Spark parquet, no MERGE or DELETE).

Pure functions: no side effects, no DB connection.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from sqlglot import exp

from shared.connector_qualify import quote_identifier, quote_table_ref
from shared.semantic.calendar_dialects import (
    CalendarRowsSource,
    CalendarSelectSource,
    _chunks,
    _get_dialect_config,
    _render,
    _render_lines,
    _sql_cast,
    calendar_source,
)
from shared.semantic.calendar_types import DEFAULT_RETAIL_WEEK_PATTERN
from shared.semantic.fiscal_year_labels import DEFAULT_FISCAL_YEAR_LABEL_FORMAT
from shared.semantic.sql_nodes import fragment, number

# Rows per MERGE / INSERT source built from literal rows. Each statement stays
# bounded; the emitter chooses a source relation the target parser accepts.
_FILL_CHUNK_ROWS = 1_000
#: Temporary table that holds an extension's days where they cannot be a relation.
_NEW_DAYS_TABLE = "tessallite_calendar_new_days"


@dataclass(frozen=True)
class CalendarBuild:
    """The statements of one calendar build, rendered for one dialect."""

    #: DDL: the empty table. Run only when the table does not exist.
    create: str
    #: DML: idempotent fill of the requested range, keyed on date_key.
    fill: str
    #: Removes the table (cleanup of a failed first build, or a type change).
    drop: str
    #: The table's columns, date_key first.
    columns: tuple[str, ...]


def emit_calendar_build(
    dialect: str,
    table_name: str,
    start_date: date,
    end_date: date,
    *,
    fiscal_year_start_month: int = 1,
    calendar_type: str = "standard",
    year_label_format: str = DEFAULT_FISCAL_YEAR_LABEL_FORMAT,
    retail_week_pattern: str = DEFAULT_RETAIL_WEEK_PATTERN,
) -> CalendarBuild:
    source = calendar_source(
        dialect, start_date, end_date,
        fiscal_year_start_month=fiscal_year_start_month,
        calendar_type=calendar_type,
        year_label_format=year_label_format, retail_week_pattern=retail_week_pattern,
    )
    config = _get_dialect_config(dialect)
    table = quote_table_ref(config.connector_name, table_name)
    if isinstance(source, CalendarSelectSource):
        if source.cte_prefix and config.fill_strategy != "replace":
            # A top-level WITH (Redshift's day spine) cannot be a MERGE source.
            raise ValueError(f"{dialect}: a WITH-prefixed calendar source needs the replace fill")
        empty = source.select.copy().where(exp.EQ(this=number(1), expression=number(0)))
        create = config.ddl_wrapper(table, empty, cte_prefix=source.cte_prefix)
        relations = [config.date_source_fn.fill_cte(start_date.isoformat(), end_date.isoformat())
                     + _render_lines(source.select)]
    else:
        return _rows_build(config, table, source, start_date, end_date)
    return _calendar_build(config, table, create, source.columns, relations, start_date, end_date)


def _rows_build(
    config, table: str, source: CalendarRowsSource, start_date: date, end_date: date, *,
    temporary: bool = False,
) -> CalendarBuild:
    """The build of a calendar made of literal rows."""
    emitter = config.row_table_emitter
    create = emitter.create(table, list(source.int_columns), list(source.text_columns),
                            config.connector_name, temporary)
    chunks = _chunks(list(source.rows), _FILL_CHUNK_ROWS)
    if config.fill_strategy == "replace":
        # A replacement fill needs no source relation. Redshift can load
        # many literal rows in one VALUES statement; SELECT/UNION ALL per
        # day makes its planner process thousands of query branches.
        relations = []
        for chunk in chunks:
            values = exp.Values(expressions=[emitter.row_tuple(row) for row in chunk])
            values.meta["row_lines"] = True
            relations.append(_render(values))
    else:
        relations = [emitter.source_relation(chunk, source.columns, config.connector_name)
                     for chunk in chunks]
    return _calendar_build(config, table, create, source.columns, relations, start_date, end_date)


def _calendar_build(
    config, table: str, create: str, columns: tuple[str, ...], relations: list[str],
    start_date: date, end_date: date,
) -> CalendarBuild:
    fill = _fill(config.fill_strategy, table, columns, relations, start_date, end_date,
                 config.connector_name)
    drop = _render(exp.Drop(this=fragment(table), kind="TABLE", exists=True)) + ";\n"
    return CalendarBuild(create=create, fill=fill, drop=drop, columns=columns)


def emit_calendar_extension(
    dialect: str,
    table_name: str,
    start_date: date,
    end_date: date,
    *,
    fiscal_year_start_month: int,
    calendar_type: str,
    year_label_format: str,
    retail_week_pattern: str,
    existing_columns: set[str],
) -> str:
    """Insert only missing keys using the columns the existing table supplies.

    Redshift accepts literal rows only directly in an INSERT, where existing
    days cannot be left out. There the calendar's own build fills a temporary
    table first, so the script needs one session (``TRANSACTIONAL_CONNECTORS``).
    """
    source = calendar_source(
        dialect, start_date, end_date,
        fiscal_year_start_month=fiscal_year_start_month,
        calendar_type=calendar_type,
        year_label_format=year_label_format,
        retail_week_pattern=retail_week_pattern, allow_single_day=True,
    )
    config = _get_dialect_config(dialect)
    connector = config.connector_name
    table = quote_table_ref(connector, table_name)
    if "date_key" not in existing_columns or existing_columns - set(source.columns):
        raise ValueError("The source table does not have a generated calendar schema.")
    columns = [quote_identifier(connector, name) for name in source.columns if name in existing_columns]
    date_key = quote_identifier(connector, "date_key")
    prefix = ""
    staged = None
    if isinstance(source, CalendarSelectSource):
        prefix = config.date_source_fn.fill_cte(start_date.isoformat(), end_date.isoformat())
        relations = [_render_lines(source.select)]
    elif config.fill_strategy == "replace":
        new_days = quote_table_ref(connector, _NEW_DAYS_TABLE)
        staged = _rows_build(config, new_days, source, start_date, end_date, temporary=True)
        relations = [_render(exp.select("*").from_(fragment(new_days)))]
    else:
        emitter = config.row_table_emitter
        relations = [
            emitter.source_relation(chunk, source.columns, connector)
            for chunk in _chunks(list(source.rows), _FILL_CHUNK_ROWS)
        ]
    scripts = []
    for relation in relations:
        select = exp.select(*(fragment(f"s.{column}") for column in columns)).from_(
            exp.Subquery(this=fragment(relation), alias=exp.TableAlias(this=exp.to_identifier("s")))
        )
        present = exp.select(number(1)).from_(fragment(f"{table} AS t")).where(
            exp.EQ(this=fragment(f"t.{date_key}"), expression=fragment(f"s.{date_key}"))
        )
        select = select.where(exp.Not(this=exp.Exists(this=present)))
        insert = exp.Insert(
            this=exp.Schema(this=fragment(table), expressions=[fragment(column) for column in columns]),
            expression=select,
        )
        # Redshift's day CTE belongs to the SELECT in INSERT ... SELECT.
        statement = _render(insert)
        if prefix:
            head, _, query = statement.partition(" SELECT ")
            statement = head + "\n" + prefix + "SELECT " + query
        scripts.append(statement + ";\n")
    if staged is not None:
        scripts = [staged.create, staged.fill, *scripts, staged.drop]
    return "".join(scripts)


def _fill(
    strategy: str, table: str, columns: tuple[str, ...], relations: list[str],
    start_date: date, end_date: date, connector: str,
) -> str:
    quoted = {name: quote_identifier(connector, name) for name in columns}
    column_list = ", ".join(quoted.values())
    date_key = quoted["date_key"]
    values = [c for c in columns if c != "date_key"]
    statements: list[str] = []
    if strategy == "replace":
        statements.append(f"DELETE FROM {table}")
    for index, relation in enumerate(relations):
        if strategy == "merge":
            updates = ", ".join(f"{quoted[c]} = s.{quoted[c]}" for c in values)
            inserted = ", ".join(f"s.{quoted[c]}" for c in columns)
            statements.append(
                f"MERGE INTO {table} AS t USING (\n{relation}\n) AS s ON t.{date_key} = s.{date_key}\n"
                f"WHEN MATCHED THEN UPDATE SET {updates}\n"
                f"WHEN NOT MATCHED THEN INSERT ({column_list}) VALUES ({inserted})"
            )
        elif strategy == "upsert":
            updates = ", ".join(f"{quoted[c]} = EXCLUDED.{quoted[c]}" for c in values)
            statements.append(
                f"INSERT INTO {table} ({column_list})\n{relation}\n"
                f"ON CONFLICT ({date_key}) DO UPDATE SET {updates}"
            )
        elif strategy == "replace":
            statements.append(f"INSERT INTO {table} ({column_list})\n{relation}")
        elif strategy == "overwrite":
            verb = "INSERT OVERWRITE TABLE" if index == 0 else "INSERT INTO"
            statements.append(f"{verb} {table}\n{relation}")
        else:
            raise ValueError(f"Unsupported calendar fill strategy: {strategy}")
    if strategy in {"merge", "upsert"}:
        # Days outside the requested range are left over from an earlier build.
        low = _render(_sql_cast(exp.Literal.string(start_date.isoformat()), "DATE"))
        high = _render(_sql_cast(exp.Literal.string(end_date.isoformat()), "DATE"))
        statements.append(f"DELETE FROM {table} WHERE {date_key} < {low} OR {date_key} > {high}")
    return "".join(f"{statement};\n" for statement in statements)


__all__ = ["CalendarBuild", "emit_calendar_build", "emit_calendar_extension"]
