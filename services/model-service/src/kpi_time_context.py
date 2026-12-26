"""Request-local source time for KPI evaluation.

The source connection owns the date and its time zone. An evaluation keeps
only the values returned by the source, without a cross-request cache. Binding and
execution stay in the ordinary governed router callback.
"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import date, datetime, timezone

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.tokens import TokenType

from shared.connector_qualify import safe_ident
from shared.semantic.parameter_placeholders import placeholder_spans


_CLOCK_NODES = (exp.CurrentDate, exp.CurrentTimestamp, exp.Localtimestamp)


def _reference_time_parts(sql: str | None) -> list[tuple[int, int, exp.Expression]]:
    """Parse complete SQL normally. In a router template parse only clock calls.

    BETWEEN @range has no second operand until binding. Keep every other
    token (including parameters, quoted identifiers and literals) verbatim.
    """
    if not sql:
        return []
    clocks = ("CURRENT_DATE", "CURRENT_TIMESTAMP", "LOCALTIMESTAMP", "NOW")
    upper = sql.upper()
    if not any(word in upper for word in clocks):
        return []
    try:
        spans = placeholder_spans(sql, "postgres") if "@" in sql else []
        if not spans:
            tree = sqlglot.parse_one(sql, read="postgres")
            return [(0, len(sql), tree)] if tree.find(*_CLOCK_NODES) is not None else []

        tokens = sqlglot.tokenize(sql, read="postgres")
        parts = []
        for i, token in enumerate(tokens):
            start, end = token.start, token.end + 1
            if sql[start:end].upper() not in clocks or any(a <= start < b for a, b, _ in spans):
                continue
            if i + 1 < len(tokens) and tokens[i + 1].token_type == TokenType.L_PAREN:
                # The only argument a clock takes is its optional precision.
                close = i + 2
                if close < len(tokens) and tokens[close].token_type == TokenType.NUMBER:
                    close += 1
                if close >= len(tokens) or tokens[close].token_type != TokenType.R_PAREN:
                    raise ValueError("Invalid KPI reference time expression")
                end = tokens[close].end + 1
            tree = sqlglot.parse_one(sql[start:end], read="postgres")
            if isinstance(tree, _CLOCK_NODES):
                parts.append((start, end, tree))
        return parts
    except SqlglotError as exc:
        raise ValueError("Invalid KPI reference time expression") from exc


def depends_on_reference_time(sql: str | None) -> bool:
    return bool(_reference_time_parts(sql))


@dataclass(frozen=True)
class KpiSourceTime:
    day_sql: str
    timestamp: object = None
    local_timestamp: object = None

    def freeze(self, sql: str | None) -> str | None:
        if not sql or self.day_sql == "CURRENT_DATE" or not (parts := _reference_time_parts(sql)):
            return sql
        reference_day = sqlglot.parse_one(self.day_sql, read="postgres")

        def replace_clock(node):
            if isinstance(node, exp.CurrentDate):
                return reference_day.copy()
            if isinstance(node, (exp.CurrentTimestamp, exp.Localtimestamp)):
                local = isinstance(node, exp.Localtimestamp)
                value = self.local_timestamp if local else self.timestamp
                try:
                    timestamp = datetime.fromisoformat(str(value))
                except (TypeError, ValueError) as exc:
                    raise ValueError("The source did not return a valid KPI reference timestamp") from exc
                if local:
                    timestamp = timestamp.replace(tzinfo=None)
                elif timestamp.tzinfo is not None:
                    # The fixed instant is independent of the source's session zone.
                    timestamp = timestamp.astimezone(timezone.utc)
                sql_type = exp.DataType.build("TIMESTAMP" if local else "TIMESTAMPTZ")
                if node.this is not None:
                    sql_type.set("expressions", [exp.DataTypeParam(this=node.this.copy())])
                return exp.cast(exp.Literal.string(timestamp.isoformat(sep=" ")), sql_type)
            return node

        for start, end, tree in reversed(parts):
            frozen = tree.transform(replace_clock).sql(dialect="postgres")
            sql = sql[:start] + frozen + sql[end:]
        return sql


class KpiTimeContext:
    def __init__(self):
        # One request/principal; entries are bounded by its model/date bindings.
        # No persistence, TTL or replica sharing; the endpoint resets the context.
        self._references: dict[tuple, KpiSourceTime] = {}
        self._lock = asyncio.Lock()

    async def reference_sql(
        self, execute, model_id, model_slug, time_column, bearer, *,
        persona_id=None, timeout_s=None, sql_sink=None, security_sink=None,
        dry_run=False, select_expr: str, fact_group_id: str | None = None,
        include_clock: bool = False, scope_where: str | None = None,
    ) -> str | KpiSourceTime:
        # A model/date/persona can bind to several independent sources. Share
        # across measures with a router-validated request group or the source
        # identity returned by execution. Until execution proves the source,
        # only an identical expression proves the same binding request.
        binding = ("group", fact_group_id) if fact_group_id else ("expression", select_expr, scope_where)
        key = (str(model_id), time_column, persona_id, binding)
        async with self._lock:
            if key in self._references:
                reference = self._references[key]
                return reference if include_clock else reference.day_sql
            # Bind the first measure and date to the request's selected source.
            # Other measures in that binding share this date, even at midnight.
            # Aggregates return a row even for an empty population; FALSE
            # avoids scanning data to read the clock.
            date_operand = safe_ident(time_column) if time_column else "*"
            # The scope stays a WHERE condition, as in the value query. Inside a
            # CASE it is a row-level expression, which no calculated measure allows.
            scope = f" AND ({scope_where})" if scope_where else ""
            query = (
                'SELECT CURRENT_DATE AS "__kpi_reference_day", '
                f'COUNT({date_operand}) AS "__kpi_reference_count", '
                f'{select_expr} AS "__kpi_reference_value", '
                'CURRENT_TIMESTAMP AS "__kpi_reference_timestamp", '
                'LOCALTIMESTAMP AS "__kpi_reference_local_timestamp" '
                f'FROM {safe_ident(model_slug)} WHERE FALSE{scope}'
            )
            if sql_sink is not None:
                sql_sink.append(query)
            answer = await execute(
                model_id, query, bearer, persona_id=persona_id,
                timeout_s=timeout_s, security_sink=security_sink,
                force_route="source",
            )
            if dry_run:
                # Bind probes collect this same statement without executing it.
                reference = KpiSourceTime("CURRENT_DATE")
                return reference if include_clock else reference.day_sql
            rows = answer.get("rows") or []
            row = rows[0] if rows else None

            def cell(alias, index):
                if isinstance(row, dict):
                    return row.get(alias)
                if isinstance(row, (list, tuple)) and len(row) > index:
                    return row[index]
                return None

            try:
                day = date.fromisoformat(str(cell("__kpi_reference_day", 0)))
            except (TypeError, ValueError) as exc:
                raise ValueError("The source did not return a valid KPI reference date") from exc
            reference = KpiSourceTime(
                f"DATE '{day.isoformat()}'",
                cell("__kpi_reference_timestamp", 3),
                cell("__kpi_reference_local_timestamp", 4),
            )
            source_id = answer.get("executed_source_id")
            if isinstance(source_id, str) and source_id:
                # A new expression may read the clock after midnight. Its
                # executed binding, not its spelling, proves which first date
                # to retain. Missing source evidence keeps expression isolation.
                source_key = (str(model_id), persona_id, ("source", source_id))
                reference = self._references.setdefault(source_key, reference)
            self._references[key] = reference
            return reference if include_clock else reference.day_sql


_ACTIVE: ContextVar[KpiTimeContext | None] = ContextVar("kpi_time_context", default=None)


def active_time_context() -> KpiTimeContext:
    return _ACTIVE.get() or KpiTimeContext()


@contextmanager
def bind_time_context():
    token = _ACTIVE.set(KpiTimeContext())
    try:
        yield
    finally:
        _ACTIVE.reset(token)
