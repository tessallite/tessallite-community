"""Observe physical reads in SQL delivered to a connector by a build."""
from datetime import datetime

import sqlglot
from sqlglot import exp
from sqlglot.optimizer.scope import traverse_scope


def physical_reads(query: exp.Query):
    """Resolve CTE aliases while retaining each occurrence of a physical read."""
    for scope in traverse_scope(query):
        for _, source in scope.selected_sources.values():
            if isinstance(source, exp.Table):
                yield source


def read_instant(table: exp.Table) -> datetime | None:
    clause = table.args.get("version") or table.args.get("when")
    if clause is None:
        return None
    if isinstance(clause, exp.HistoricalData):
        assert clause.this == "AT" and clause.args["kind"] == "TIMESTAMP"
    else:
        assert isinstance(clause, exp.Version) and clause.args["kind"] == "AS OF"
    literal, = clause.expression.find_all(exp.Literal)
    return datetime.fromisoformat(literal.this)


def checked_source_query(
    sql: str, dialect: str, relations: set[tuple[str, ...]], instant: datetime | None,
) -> exp.Query:
    statement = sqlglot.parse_one(sql, read=dialect)
    query = statement.expression if isinstance(statement, exp.Create) else statement
    assert isinstance(query, exp.Query)
    reads = list(physical_reads(query))
    assert {tuple(part.name for part in table.parts) for table in reads} == relations
    for table in reads:
        assert read_instant(table) == instant, table
    return query


def install_source_catalogue(monkeypatch, *, view: str | None = None) -> None:
    """The source's own catalogue: every relation is a table, except ``view``."""
    async def discover(_connection, *, schema, table_filter, tenant_session=None):
        kind = "VIEW" if table_filter == view else "TABLE"
        return {"tables": [{"schema": schema, "table": table_filter, "type": kind}], "truncated": False}

    monkeypatch.setattr("shared.source_introspection.discover_tables", discover)
