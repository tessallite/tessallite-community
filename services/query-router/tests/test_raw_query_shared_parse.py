"""One parse of a query's text per request, never a tree of another text (Bug-6961)."""
from __future__ import annotations

import dataclasses
from unittest.mock import patch

import sqlglot

from src.ir.logical_query import LogicalQuery, raw_query_statement, raw_query_statements


def _query(sql: str) -> LogicalQuery:
    fields = {f.name: None for f in dataclasses.fields(LogicalQuery) if f.default is dataclasses.MISSING
              and f.default_factory is dataclasses.MISSING}
    fields.update(model_id="m", protocol="jdbc", raw_query=sql,
                  requested_measures=[], requested_dimensions=[])
    return LogicalQuery(**fields)


def test_readers_share_one_parse_and_each_gets_its_own_copy():
    query = _query('SELECT "region", SUM("amount") FROM "modely" GROUP BY "region"')
    with patch("sqlglot.parse", wraps=sqlglot.parse) as parse:
        first = raw_query_statement(query)
        first.set("group", None)  # a reader that changes its tree
        second = raw_query_statement(query)
        raw_query_statements(query)
    assert parse.call_count == 1
    assert second.args.get("group") is not None


def test_a_replaced_text_is_parsed_again():
    query = _query('SELECT "region" FROM "modely"')
    raw_query_statement(query)
    query.raw_query = 'SELECT "channel" FROM "modely"'
    assert raw_query_statement(query).expressions[0].name == "channel"

    copied = dataclasses.replace(query, raw_query='SELECT "store" FROM "modely"')
    assert raw_query_statement(copied).expressions[0].name == "store"
    assert "_raw_query_parse" not in dataclasses.asdict(query)


def test_readers_get_the_original_grouping_even_when_ir_uses_empty_grain():
    """Bug-14109."""
    from src.parsing.sql_parser import parse_sql_to_ir

    query = parse_sql_to_ir("SELECT SUM(amount) FROM modely GROUP BY ()", "m")
    with patch("sqlglot.parse", wraps=sqlglot.parse) as parse:
        tree = raw_query_statement(query)
        tree.set("group", None)
        assert raw_query_statement(query).args.get("group") is not None

    assert parse.call_count == 0
    assert query.grain == []
    assert query.explicit_empty_grouping
