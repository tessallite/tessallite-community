"""JDBC dispatch preserves client SQL and protocol result aliases."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

_GATEWAY_SRC = str(Path(__file__).resolve().parents[1] / "src")
if _GATEWAY_SRC not in sys.path:
    sys.path.insert(0, _GATEWAY_SRC)

from jdbc.server import (
    PGWireServer,
    _apply_projection_aliases,
)






@pytest.mark.parametrize("mode", ["simple", "extended"])
@pytest.mark.parametrize("query", [
    ' SELECT a.region AS "Area", a.revenue FROM public.modelx_analyst AS a ORDER BY "Area"; ',
    'SELECT a.region, a.revenue, SUM(a.revenue) FROM modelx AS a',
    "SELECT * FROM @top_cities LIMIT 3 OFFSET 1",
    "SELECT f.region FROM modelx__sales AS f WHERE f.region = 'modelx__sales'",
    "SELECT SUM(revenue) AS revenue FROM modelx\n/* benchmark execution marker */",
    # Bug-11902: the router owns alias precedence on both JDBC paths.
    "SELECT region AS priority, revenue FROM sales ORDER BY priority LIMIT 1",
    "SELECT region AS priority, revenue FROM sales ORDER BY sales.priority LIMIT 1",
])
async def test_client_select_is_forwarded_unchanged(monkeypatch, mode, query):
    """Protocol framing preserves the complete SQL request (Bug-11742, Bug-17048)."""
    import json
    import httpx
    from unittest.mock import AsyncMock
    from test_session_var_capture import _FakeWriter, _backend_messages

    server = PGWireServer()
    server._jwt_token = "test-token"
    server._tenant_slug = "fixture"
    server._model_id = "model-1"
    aliases = {"modelx_analyst": "modelx", "modelx__sales": "modelx"}
    server._table_model_id = {name: "model-1" for name in (*aliases, "@top_cities")}
    server._table_model_id["foreign"] = "model-2"
    server._table_query_name = {**aliases, "@top_cities": "@top_cities", "foreign": "another_model"}
    monkeypatch.setattr(server, "_revalidate_session", AsyncMock())
    bodies = []

    def owner(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(400, json={"detail": "Owner parsed the statement"})

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(owner), **kw))
    if mode == "extended":
        _, _, error = await server._execute_for_extended(query)
        assert error == ("Owner parsed the statement", "42601")
    else:
        writer = _FakeWriter()
        await server._handle_user_query(query, writer)
        assert [kind for kind, _ in _backend_messages(writer)] == ["E", "Z"]
    assert len(bodies) == 1
    assert bodies[0]["raw_query"] == query
    assert bodies[0]["relation_aliases"] == aliases
    assert "force_route" not in bodies[0]


@pytest.mark.parametrize("mode", ["simple", "extended"])
@pytest.mark.parametrize("sort,expected", [
    ("priority", ["A", "100"]), ("sales.priority", ["B", "200"]),
])
async def test_detail_alias_collision_returns_the_requested_top_row(monkeypatch, mode, sort, expected):
    """Bug-11902: both JDBC handlers use the real raw owner before LIMIT.

    Only metadata and source I/O are fixtures. The raw SQL is executed on
    SQLite; this test never substitutes a preselected row for the rewriter.
    """
    import json
    import sqlite3
    from unittest.mock import AsyncMock

    import httpx
    import src
    from jdbc import protocol
    from test_session_var_capture import _FakeWriter, _backend_messages

    router = Path(__file__).resolve().parents[2] / "query-router"
    monkeypatch.setattr(src, "__path__", [*src.__path__, str(router / "src")])
    monkeypatch.syspath_prepend(str(router / "tests"))
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.rewrite.raw_sql import rewrite_for_raw
    from test_rewrite_raw import _MockDB, _bound, _column, _dimension, _measure, _patch_graph, _table

    fact = _table("sales", table_type="fact", alias="f")
    region, revenue, priority = (
        _column("region", fact), _column("revenue", fact, "numeric"), _column("priority", fact, "int4"),
    )
    _patch_graph(monkeypatch, [fact], [], [region, revenue, priority])
    query = f"SELECT region AS priority, revenue FROM sales ORDER BY {sort} LIMIT 1"

    async def owner(request):
        body = json.loads(request.content)
        assert body["raw_query"] == query
        bound = _bound([_measure("revenue", revenue)], [_dimension("region", region)])
        bound.logical_query = parse_sql_to_ir(body["raw_query"], str(bound.model.id), protocol="jdbc")
        bound.resolved_dimensions_by_name["priority"] = _dimension("priority", priority)
        sql = await rewrite_for_raw(bound, _MockDB({}, [], {}, {}), target_dialect="postgres")
        with sqlite3.connect(":memory:") as source:
            source.execute("CREATE TABLE sales(region TEXT, revenue NUMERIC, priority INTEGER)")
            source.executemany("INSERT INTO sales VALUES (?, ?, ?)", [("A", 100, 2), ("B", 200, 1)])
            result = source.execute(sql)
            columns = [item[0] for item in result.description]
            rows = [dict(zip(columns, row)) for row in result]
        return httpx.Response(200, json={"columns": columns, "rows": rows})

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(owner), **kw))
    server = TestBug5581ProjectionAliases()._make_server()
    server._model_id = "model-1"
    monkeypatch.setattr(server, "_revalidate_session", AsyncMock())
    if mode == "extended":
        columns, rows, error = await server._execute_for_extended(query)
        assert error is None
        assert [name for name, _ in columns] == ["priority", "revenue"]
        assert rows == [expected]
    else:
        writer = _FakeWriter()
        await server._handle_user_query(query, writer)
        messages = _backend_messages(writer)
        assert [kind for kind, _ in messages] == ["T", "D", "C", "Z"]
        assert messages[1][1] == protocol.data_row(expected)[5:]


class TestBug5580RetryIntent:
    def _make_server(self):
        server = PGWireServer()
        server._catalogue = None
        server._jwt_token = "token"
        server._tenant_slug = "tenant"
        server._client_kind = None
        server._looker_relations = {}
        server._tls_active = True
        server._session_vars = {}
        server._table_model_id = {"modelx": "model-1"}
        server._table_include_hidden = {"modelx": False}
        server._table_persona_id = {"modelx": None}
        server._table_columns = {
            "modelx": [
                {"name": "region", "kind": "dimension", "data_type": "text"},
                {"name": "revenue", "kind": "measure", "data_type": "numeric"},
                {"name": "cost", "kind": "measure", "data_type": "numeric"},
            ]
        }
        return server

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mode", ["simple", "extended"])
    async def test_unreachable_measure_error_reaches_both_wire_paths_without_retry(self, monkeypatch, mode):
        """Bug-14151: preserve the router refusal, SQLSTATE and submitted query."""
        from unittest.mock import AsyncMock

        from jdbc import protocol, server as jdbc_server
        from src.router_client import QueryRouterError
        from test_session_var_capture import _FakeWriter, _backend_messages

        calls = []
        message = "Cost has no compatible dimensions in this model."
        query = "SELECT region, revenue, cost FROM modelx GROUP BY region"

        async def fake_execute_query(**kwargs):
            calls.append(kwargs["sql"])
            raise QueryRouterError(message, 400, sqlstate="42601")

        monkeypatch.setattr(jdbc_server, "execute_query", fake_execute_query)
        server = self._make_server()
        monkeypatch.setattr(server, "_revalidate_session", AsyncMock())
        if mode == "extended":
            columns, rows, error = await server._execute_for_extended(query)
            assert columns is None and rows is None
            assert error == (message, "42601")
        else:
            writer = _FakeWriter()
            await server._handle_user_query(query, writer)
            messages = _backend_messages(writer)
            assert [kind for kind, _ in messages] == ["E", "Z"]
            assert messages[0][1] == protocol.error_response(message, code="42601")[5:]

        assert calls == [query]


class TestBug5581ProjectionAliases:
    def test_non_identity_alias_preserved_in_gateway_output(self):
        sql = 'SELECT "col1" AS "Customer Name", "col2" FROM "modelx"'
        columns, rows = _apply_projection_aliases(
            sql,
            [{"name": "col1", "type": "text"}, {"name": "col2", "type": "int"}],
            [{"col1": "Acme", "col2": 7}],
        )
        assert columns == [
            {"name": "Customer Name", "type": "text"},
            {"name": "col2", "type": "int"},
        ]
        assert rows == [{"Customer Name": "Acme", "col2": 7}]

    def _make_server(self):
        server = PGWireServer()
        server._catalogue = None
        server._jwt_token = "token"
        server._tenant_slug = "tenant"
        server._client_kind = None
        server._looker_relations = {}
        server._tls_active = True
        server._session_vars = {}
        server._table_model_id = {"modelx": "model-1"}
        server._table_include_hidden = {"modelx": False}
        server._table_persona_id = {"modelx": None}
        server._table_columns = {
            "modelx": [
                {"name": "region", "kind": "dimension", "data_type": "text"},
                {"name": "revenue", "kind": "measure", "data_type": "numeric"},
            ]
        }
        return server

    @pytest.mark.asyncio
    async def test_extended_query_preserves_direct_projection_aliases(self, monkeypatch):
        from jdbc import server as jdbc_server

        async def fake_execute_query(**kwargs):
            assert kwargs["sql"] == 'SELECT "region" AS "Sales Region", revenue FROM modelx GROUP BY region'
            return {
                "columns": ["region", "revenue"],
                "rows": [{"region": "EMEA", "revenue": 12.5}],
            }

        monkeypatch.setattr(jdbc_server, "execute_query", fake_execute_query)
        server = self._make_server()

        cols, rows, err = await server._execute_for_extended(
            'SELECT "region" AS "Sales Region", revenue FROM modelx GROUP BY region'
        )

        assert err is None
        assert [name for name, _oid in cols] == ["Sales Region", "revenue"]
        assert rows == [["EMEA", "12.5"]]




class TestBug10295AliasSwap:
    def test_swapped_aliases_keep_both_values(self):
        cols, rows = _apply_projection_aliases(
            "SELECT amount AS fee, fee AS amount FROM modely",
            ["amount", "fee"],
            [{"amount": 100, "fee": 2}],
        )
        assert cols == ["fee", "amount"]
        assert rows == [{"fee": 100, "amount": 2}]


class TestRepeatedProjectionAliases:
    """Repeated measure projections retain each JDBC output position."""

    @pytest.mark.parametrize("computed_label,repeat_label", [
        ("amount", "country_1"), ("country_1", "country_2"),
    ])
    async def test_repeated_dimensions_with_source_named_aggregate_reach_simple_client(
        self, monkeypatch, computed_label, repeat_label,
    ):
        """Bug-11875: source computed labels reserve suffixes without blocking repeats."""
        from jdbc import server as jdbc_server
        from jdbc import protocol as proto
        from test_session_var_capture import _FakeWriter, _backend_messages

        sql = "SELECT country, country, SUM(amount) FROM modelx GROUP BY country"

        async def execute(**kwargs):
            assert kwargs["sql"] == sql
            return {
                "columns": ["country", repeat_label, computed_label],
                "rows": [{"country": "UK", repeat_label: "UK", computed_label: "1250"}],
            }

        monkeypatch.setattr(jdbc_server, "execute_query", execute)
        server = TestBug5581ProjectionAliases()._make_server()
        server._table_columns["modelx"] = [
            {"name": "country", "data_type": "text"},
            {"name": "amount", "data_type": "numeric"},
        ]
        writer = _FakeWriter()
        await server._handle_user_query(sql, writer)
        messages = _backend_messages(writer)
        assert [kind for kind, _ in messages] == ["T", "D", "C", "Z"]
        assert messages[0][1] == proto.row_description([
            ("country", proto.OID_TEXT), ("country", proto.OID_TEXT),
            ("sum", proto.OID_NUMERIC),
        ])[5:]
        assert messages[1][1] == proto.data_row(["UK", "UK", "1250"])[5:]

    def test_repeated_aliases_restore_from_executor_disambiguated_columns(self):
        """Bug-10703: duplicate source labels keep the client's two aliases."""
        sql = (
            "SELECT base_currency, base_amount AS a, base_amount AS b "
            "FROM modely GROUP BY base_currency"
        )
        columns, rows = _apply_projection_aliases(
            sql,
            [
                {"name": "base_currency", "type": "text"},
                {"name": "base_amount", "type": "numeric"},
                {"name": "base_amount_1", "type": "numeric"},
            ],
            [{"base_currency": "USD", "base_amount": 12.5, "base_amount_1": 8.25}],
        )

        assert [column["name"] for column in columns] == [
            "base_currency", "a", "b",
        ]
        assert rows == [{
            "base_currency": "USD", "a": 12.5, "b": 8.25,
        }]

    def test_repeated_unaliased_outputs_preserve_each_value_positionally(self):
        """Bug-10703: duplicate requested names cannot share a dict-row key."""
        columns, rows = _apply_projection_aliases(
            "SELECT base_currency, base_amount, base_amount FROM modely",
            [
                {"name": "base_currency", "type": "text"},
                {"name": "base_amount", "type": "numeric"},
                {"name": "base_amount_1", "type": "numeric"},
            ],
            [{"base_currency": "USD", "base_amount": 12.5,
              "base_amount_1": 8.25}],
        )

        assert [column["name"] for column in columns] == [
            "base_currency", "base_amount", "base_amount",
        ]
        assert rows == [["USD", 12.5, 8.25]]

    def test_repeated_aliases_preserve_names_and_values_by_projection(self):
        # Bug-10703: a source-name -> alias map loses the first output label
        # when one governed measure is projected more than once.
        sql = "SELECT base_amount, base_amount AS a, base_amount AS b FROM modely"
        columns, rows = _apply_projection_aliases(
            sql,
            [
                {"name": "base_amount", "type": "numeric"},
                {"name": "base_amount", "type": "numeric"},
                {"name": "base_amount", "type": "numeric"},
            ],
            [{"base_amount": 12.5}],
        )

        assert [column["name"] for column in columns] == ["base_amount", "a", "b"]
        assert rows == [{"base_amount": 12.5, "a": 12.5, "b": 12.5}]

    def test_identity_alias_and_first_alias_keep_their_output_names(self):
        sql = "SELECT base_amount AS base_amount, base_amount AS a FROM modely"
        columns, rows = _apply_projection_aliases(
            sql,
            ["base_amount", "base_amount"],
            [{"base_amount": 12.5}],
        )

        assert columns == ["base_amount", "a"]
        assert rows == [{"base_amount": 12.5, "a": 12.5}]

    def test_later_bare_projection_keeps_its_name_after_an_alias(self):
        sql = "SELECT base_amount AS a, base_amount FROM modely"
        columns, rows = _apply_projection_aliases(
            sql,
            ["base_amount", "base_amount"],
            [{"base_amount": 12.5}],
        )

        assert columns == ["a", "base_amount"]
        assert rows == [{"base_amount": 12.5, "a": 12.5}]

    def test_reversed_aliases_keep_ordinal_column_names_and_values(self):
        sql = "SELECT base_amount AS b, base_amount AS a FROM modely"
        columns, rows = _apply_projection_aliases(
            sql,
            ["base_amount", "base_amount"],
            [[12.5, 12.5]],
        )

        assert columns == ["b", "a"]
        assert rows == [[12.5, 12.5]]

    def test_repeated_unaliased_dimensions_with_aggregate_restore_describe_names(self):
        """Bug-10821: unaliased region_code, region_code, SUM(...) matches Describe."""
        sql = (
            "SELECT region_code, region_code, SUM(base_amount) AS amt "
            "FROM project1.modely GROUP BY region_code ORDER BY region_code"
        )
        columns, rows = _apply_projection_aliases(
            sql,
            [
                {"name": "region_code", "type": "text"},
                {"name": "region_code_1", "type": "text"},
                {"name": "amt", "type": "numeric"},
            ],
            [{"region_code": "LON", "region_code_1": "LON", "amt": "1.5"}],
        )

        assert [column["name"] for column in columns] == [
            "region_code", "region_code", "amt",
        ]
        assert rows == [["LON", "LON", "1.5"]]

    def test_repeated_aliased_dimensions_with_aggregate_restore_each_alias(self):
        """Bug-10821: r1/r2 + SUM no longer collapses to the last alias."""
        sql = (
            "SELECT region_code AS r1, region_code AS r2, SUM(base_amount) AS amt "
            "FROM project1.modely GROUP BY region_code ORDER BY region_code"
        )
        columns, rows = _apply_projection_aliases(
            sql,
            [
                {"name": "region_code", "type": "text"},
                {"name": "region_code_1", "type": "text"},
                {"name": "amt", "type": "numeric"},
            ],
            [{"region_code": "LON", "region_code_1": "LON", "amt": "1.5"}],
        )

        assert [column["name"] for column in columns] == ["r1", "r2", "amt"]
        assert rows == [{"r1": "LON", "r2": "LON", "amt": "1.5"}]

    def test_measure_first_repeated_unaliased_dimensions_with_aggregate(self):
        """Bug-10821: SUM first, then two bare region_code occurrences."""
        sql = (
            "SELECT SUM(base_amount) AS amt, region_code, region_code "
            "FROM project1.modely GROUP BY region_code ORDER BY region_code"
        )
        columns, rows = _apply_projection_aliases(
            sql,
            [
                {"name": "amt", "type": "numeric"},
                {"name": "region_code", "type": "text"},
                {"name": "region_code_1", "type": "text"},
            ],
            [{"amt": "1.5", "region_code": "LON", "region_code_1": "LON"}],
        )

        assert [column["name"] for column in columns] == [
            "amt", "region_code", "region_code",
        ]
        assert rows == [["1.5", "LON", "LON"]]




class TestRealSuffixedColumnBesideARepeat:
    """Bug-11584: a real column x_1 is not a repeat of x; labels follow position."""

    def test_x_x1_and_aliased_repeat_keep_each_label_on_its_value(self):
        columns, rows = _apply_projection_aliases(
            "SELECT x, x_1, x AS last_x FROM modely",
            [{"name": "x", "type": "numeric"}, {"name": "x_1", "type": "numeric"},
             {"name": "x_2", "type": "numeric"}],
            [{"x": 1, "x_1": 2, "x_2": 3}],
        )
        assert [c["name"] for c in columns] == ["x", "x_1", "last_x"]
        assert rows == [{"x": 1, "x_1": 2, "last_x": 3}]

    def test_aliased_repeat_before_a_real_suffixed_column(self):
        # The executor names the repeat x_2: x_1 is already the real column.
        columns, rows = _apply_projection_aliases(
            "SELECT x, x AS alias, x_1 FROM modely",
            [{"name": "x", "type": "numeric"}, {"name": "x_2", "type": "numeric"},
             {"name": "x_1", "type": "numeric"}],
            [{"x": 1, "x_2": 3, "x_1": 2}],
        )
        assert [c["name"] for c in columns] == ["x", "alias", "x_1"]
        assert rows == [{"x": 1, "alias": 3, "x_1": 2}]

    def test_true_repeats_still_restore_by_position(self):
        columns, rows = _apply_projection_aliases(
            "SELECT x AS a, x AS b FROM modely",
            [{"name": "x", "type": "numeric"}, {"name": "x_1", "type": "numeric"}],
            [{"x": 5, "x_1": 6}],
        )
        assert [c["name"] for c in columns] == ["a", "b"]
        assert rows == [{"a": 5, "b": 6}]
