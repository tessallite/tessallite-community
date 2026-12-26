"""Known answers for aggregate lifecycle tests at the source I/O boundary."""
import sqlite3
from contextlib import closing

from shared.semantic.aggregate_model_query import CompiledAggregateModelQuery
from shared.tests.historical_reads import checked_source_query, physical_reads


def compiled_function_query(connector: str) -> CompiledAggregateModelQuery:
    projection = "CONCAT(first, last)" if connector == "redshift" else "LEAST(a, b)"
    # The compiler supplies the physical names and their deployed types.
    sql = (
        f"SELECT {projection} AS country, SUM(amount) AS revenue__sum, "
        'COUNT(*) AS __row_count__count FROM "inputs" GROUP BY 1'
    )
    return CompiledAggregateModelQuery(
        raw_query=sql,
        sql=sql,
        output_columns=("country", "revenue__sum", "__row_count__count"),
        source_schema={"inputs": {"first": "VARCHAR(32)", "last": "VARCHAR(32)",
                                  "a": "INTEGER", "b": "INTEGER", "amount": "INTEGER"}},
    )


def stored_function_rows(create_sql: str, connector: str, *, instant=None) -> set[tuple]:
    select = checked_source_query(create_sql, connector, {("inputs",)}, instant)
    # SQLite represents the verified source state with its one inputs table.
    for table in physical_reads(select):
        table.set("version", None)
        table.set("when", None)
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE inputs(first varchar, last varchar, a int, b int, amount int)")
        db.execute("INSERT INTO inputs VALUES ('Ada', NULL, NULL, 4, 10), (NULL, 'Ada', 4, NULL, 20)")
        db.execute("CREATE TABLE rollup AS " + select.sql(dialect="sqlite"))
        return set(db.execute("SELECT * FROM rollup"))
