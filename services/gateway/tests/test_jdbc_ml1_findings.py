"""Business-outcome tests for the ML1 JDBC-gateway findings (F-001-03..15).

Each test asserts the user-visible behaviour the finding called wrong:

  F-001-03  catalogue routing decided by AST, not substring; catalogue-shaped
            SQLite failures surface as an error, not a fake empty success.
  F-001-04  unquoted identifiers are case-folded (FROM MODELX resolves).
  F-001-05  FROM-less SELECTs are evaluated/rejected, never echoed as text.
  F-001-06  parameter quoting respects the declared OID / strict numeric form.
  F-001-07  oversize pre-auth frames are rejected before allocation.
  F-001-09  $KPIs honours the query's projection / filter / limit.
  F-001-12  a CancelRequest is recognised and closed gracefully.
  F-001-14  the INFO statement log strips literals.
"""
from __future__ import annotations

from shared.semantic.kpi_rowset import evaluate_kpi_query

import struct
from decimal import Decimal

import pytest

from src.jdbc import protocol as proto
from src.jdbc.catalogue import CatalogueDB, CatalogueQueryError
from src.jdbc.server import PGWireServer, _redact_sql_for_log


# ---------------------------------------------------------------------------
# Catalogue fixture
# ---------------------------------------------------------------------------

MODEL_NAMES = ["modelx"]
TABLE_COLUMNS = {
    "modelx": [
        {"name": "region", "display_name": "Region", "description": "",
         "data_type": "text", "is_hidden": False},
        {"name": "note", "display_name": "Note", "description": "",
         "data_type": "text", "is_hidden": False},
    ],
}
TABLE_MODEL_ID = {"modelx": "m1"}


def _make_catalogue() -> CatalogueDB:
    return CatalogueDB(
        model_names=MODEL_NAMES,
        table_columns=TABLE_COLUMNS,
        table_model_id=TABLE_MODEL_ID,
        tenant_slug="acme",
    )


# ---------------------------------------------------------------------------
# F-001-03 — catalogue regex hijack + silent-empty
# ---------------------------------------------------------------------------

class TestCatalogueAstRouting:
    def test_model_query_with_catalogue_token_in_literal_is_forwarded(self):
        cat = _make_catalogue()
        # The literal mentions pg_class but the only relation is a model table:
        # must NOT be hijacked to the catalogue engine → returns None (forward).
        result = cat.execute("SELECT * FROM modelx WHERE note LIKE '%pg_class%'")
        assert result is None
        cat.close()

    def test_current_setting_in_literal_is_forwarded(self):
        cat = _make_catalogue()
        result = cat.execute("SELECT region FROM modelx WHERE note = 'current_setting('")
        assert result is None
        cat.close()

    def test_genuine_catalogue_query_still_routes(self):
        cat = _make_catalogue()
        result = cat.execute("SELECT relname FROM pg_class")
        assert result is not None
        cat.close()

    def test_fromless_metadata_probe_routes(self):
        cat = _make_catalogue()
        # FROM-less probes like SELECT version() / session_user must still
        # reach the catalogue engine.
        assert cat.execute("SELECT version()") is not None
        assert cat.execute("SELECT session_user") is not None
        cat.close()

    def test_current_catalog_keyword_returns_database(self):
        # Jaspersoft Studio sends `select current_catalog` on every connect and
        # drops the connection when it fails (Bug-10535).
        cat = _make_catalogue()
        result = cat.execute("select current_catalog")
        assert result is not None
        _cols, rows = result
        assert rows == [[cat._tenant_slug]]
        cat.close()

    def test_information_schema_query_routes(self):
        cat = _make_catalogue()
        result = cat.execute("SELECT table_name FROM information_schema.tables")
        assert result is not None
        cat.close()

    def test_catalogue_failure_raises_instead_of_empty(self):
        cat = _make_catalogue()
        # Catalogue-shaped (references pg_class) but selects a column that does
        # not exist → SQLite error must surface as CatalogueQueryError, not a
        # fabricated empty success.
        with pytest.raises(CatalogueQueryError):
            cat.execute("SELECT no_such_column FROM pg_class")
        cat.close()


# ---------------------------------------------------------------------------
# F-001-04 — case folding
# ---------------------------------------------------------------------------

class TestCaseFolding:
    def _server(self) -> PGWireServer:
        s = PGWireServer()
        s._table_model_id = {"modelx": "m1", "modelx$KPIs": "m1"}
        s._table_include_hidden = {"modelx": False, "modelx$KPIs": False}
        s._table_persona_id = {"modelx": None, "modelx$KPIs": None}
        return s

    def test_uppercase_relation_resolves(self):
        s = self._server()
        model_id, _, _ = s._resolve_model_id_and_variant("SELECT * FROM MODELX")
        assert model_id == "m1"

    def test_mixedcase_relation_resolves(self):
        s = self._server()
        model_id, _, _ = s._resolve_model_id_and_variant("SELECT * FROM Modelx")
        assert model_id == "m1"

    def test_kpi_table_resolves_case_insensitively(self):
        s = self._server()
        model_id, _, _ = s._resolve_model_id_and_variant('SELECT * FROM "modelx$KPIs"')
        assert model_id == "m1"


# ---------------------------------------------------------------------------
# F-001-05 — constant SELECT evaluation via catalogue
# ---------------------------------------------------------------------------

class TestConstantSelectEval:
    def test_arithmetic_evaluated_not_echoed(self):
        cat = _make_catalogue()
        result = cat.evaluate_constant_select("SELECT 1+1")
        assert result is not None
        _, rows = result
        assert rows == [["2"]]
        cat.close()

    def test_now_evaluates_to_timestamp(self):
        cat = _make_catalogue()
        result = cat.evaluate_constant_select("SELECT now()")
        assert result is not None
        _, rows = result
        assert rows and rows[0][0] and rows[0][0] != "now()"
        cat.close()

    def test_table_query_rejected_by_authorizer(self):
        cat = _make_catalogue()
        # A table read is refused with PostgreSQL's reason, never answered.
        with pytest.raises(CatalogueQueryError) as refused:
            cat.evaluate_constant_select("SELECT * FROM modelx")
        assert refused.value.sqlstate == "42P01"
        cat.close()


# ---------------------------------------------------------------------------
# F-001-07 — frame-length caps
# ---------------------------------------------------------------------------

class _FakeReader:
    def __init__(self, data: bytes):
        self._data = data
        self._pos = 0

    async def readexactly(self, n: int) -> bytes:
        chunk = self._data[self._pos:self._pos + n]
        self._pos += n
        return chunk


class TestFrameCaps:
    @pytest.mark.asyncio
    async def test_oversize_startup_rejected(self):
        # Declared length far beyond the 10 KB startup cap.
        header = struct.pack("!I", proto.MAX_STARTUP_LEN + 100)
        reader = _FakeReader(header)
        with pytest.raises(proto.FrameTooLargeError):
            await proto.read_startup(reader)

    @pytest.mark.asyncio
    async def test_oversize_message_rejected(self):
        payload = b"Q" + struct.pack("!I", proto.MAX_MESSAGE_LEN + 100)
        reader = _FakeReader(payload)
        with pytest.raises(proto.FrameTooLargeError):
            await proto.read_message(reader)

    @pytest.mark.asyncio
    async def test_normal_startup_accepted(self):
        body = struct.pack("!I", proto.PROTOCOL_VERSION) + b"database\x00acme\x00\x00"
        frame = struct.pack("!I", len(body) + 4) + body
        result = await proto.read_startup(_FakeReader(frame))
        assert result["type"] == "startup"
        assert result["params"]["database"] == "acme"


# ---------------------------------------------------------------------------
# F-001-09 — $KPIs projection / filter / limit
# ---------------------------------------------------------------------------

KPI_COLUMNS = [
    "kpi_name", "value", "target", "status",
    "status_label", "trend_pct", "formatted_value", "evaluated_at",
]
KPI_ROWS = [
    {"kpi_name": "Margin", "value": 0.42, "target": 0.40, "status": 1,
     "status_label": "On Track", "trend_pct": 2.5, "formatted_value": "42%",
     "evaluated_at": "2026-06-01T00:00:00"},
    {"kpi_name": "Churn", "value": 0.10, "target": 0.05, "status": 2,
     "status_label": "Off Track", "trend_pct": -1.0, "formatted_value": "10%",
     "evaluated_at": "2026-06-01T00:00:00"},
    {"kpi_name": "NPS", "value": 30.0, "target": 25.0, "status": 0,
     "status_label": "Unknown", "trend_pct": 0.0, "formatted_value": "30",
     "evaluated_at": "2026-06-01T00:00:00"},
]


class TestKpiShaping:
    def test_filter_applied(self):
        s = PGWireServer()
        cols, rows, err = evaluate_kpi_query(
            'SELECT * FROM "modelx$KPIs" WHERE status = 2',
            list(KPI_COLUMNS), [dict(r) for r in KPI_ROWS],
        )
        assert err is None
        assert len(rows) == 1
        # status is column index 3
        assert rows[0][0] == "Churn"

    def test_projection_applied(self):
        s = PGWireServer()
        cols, rows, err = evaluate_kpi_query(
            'SELECT kpi_name, value FROM "modelx$KPIs"',
            list(KPI_COLUMNS), [dict(r) for r in KPI_ROWS],
        )
        assert err is None
        assert cols == ["kpi_name", "value"]
        assert all(len(r) == 2 for r in rows)
        # Bug-11652: numeric KPI values come back as exact decimals.
        assert rows[0] == ["Margin", Decimal("0.42")]

    def test_limit_applied(self):
        s = PGWireServer()
        _, rows, err = evaluate_kpi_query(
            'SELECT * FROM "modelx$KPIs" LIMIT 1',
            list(KPI_COLUMNS), [dict(r) for r in KPI_ROWS],
        )
        assert err is None
        assert len(rows) == 1

    def test_order_by_desc(self):
        s = PGWireServer()
        _, rows, err = evaluate_kpi_query(
            'SELECT kpi_name, value FROM "modelx$KPIs" ORDER BY value DESC',
            list(KPI_COLUMNS), [dict(r) for r in KPI_ROWS],
        )
        assert err is None
        values = [r[1] for r in rows]
        assert values == sorted(values, reverse=True)

    def test_combined_projection_filter(self):
        s = PGWireServer()
        cols, rows, err = evaluate_kpi_query(
            'SELECT kpi_name FROM "modelx$KPIs" WHERE value > 0.2',
            list(KPI_COLUMNS), [dict(r) for r in KPI_ROWS],
        )
        assert err is None
        names = {r[0] for r in rows}
        assert names == {"Margin", "NPS"}
        assert cols == ["kpi_name"]

    def test_unsupported_predicate_returns_error(self):
        """Bug-5185: a predicate that cannot be evaluated returns an error, not
        the full unfiltered rowset."""
        s = PGWireServer()
        cols, rows, err = evaluate_kpi_query(
            'SELECT * FROM "modelx$KPIs" WHERE no_such_fn(kpi_name) = \'X\'',
            list(KPI_COLUMNS), [dict(r) for r in KPI_ROWS],
        )
        assert err is not None
        assert rows == []

    def test_bug_10308_power_bi_grouped_count(self):
        """Power BI DirectQuery's statement: GROUP BY with COUNT and LIMIT."""
        s = PGWireServer()
        cols, rows, err = evaluate_kpi_query(
            'select "rows"."kpi_name" as "kpi_name", count(1) as "a0" '
            'from "project1"."modelx$KPIs" "rows" group by "kpi_name" limit 1000001',
            list(KPI_COLUMNS), [dict(r) for r in KPI_ROWS],
        )
        assert err is None
        assert cols == ["kpi_name", "a0"]
        assert sorted(rows) == sorted([r["kpi_name"], 1] for r in KPI_ROWS)

    def test_bug_10308_aggregates_over_kpi_rows(self):
        s = PGWireServer()
        cols, rows, err = evaluate_kpi_query(
            'SELECT status, SUM(value) AS total FROM "modelx$KPIs" '
            'GROUP BY status ORDER BY status',
            list(KPI_COLUMNS), [dict(r) for r in KPI_ROWS],
        )
        assert err is None
        expected: dict = {}
        for r in KPI_ROWS:
            expected[r["status"]] = expected.get(r["status"], 0) + Decimal(repr(r["value"]))
        assert rows == [[k, expected[k]] for k in sorted(expected)]

    def test_bug_10308_other_tables_are_refused(self):
        s = PGWireServer()
        cols, rows, err = evaluate_kpi_query(
            'SELECT k.kpi_name FROM "modelx$KPIs" k JOIN modelx m ON TRUE',
            list(KPI_COLUMNS), [dict(r) for r in KPI_ROWS],
        )
        assert err is not None
        assert rows == []


# ---------------------------------------------------------------------------
# F-001-12 — CancelRequest recognition
# ---------------------------------------------------------------------------

class TestCancelRequest:
    @pytest.mark.asyncio
    async def test_cancel_request_recognised(self):
        body = struct.pack("!III", proto.CANCEL_REQUEST_CODE, 123, 456)
        frame = struct.pack("!I", len(body) + 4) + body
        result = await proto.read_startup(_FakeReader(frame))
        assert result["type"] == "cancel"
        assert result["pid"] == 123
        assert result["secret"] == 456

    def test_backend_key_data_advertises_secret(self):
        seq = proto.startup_sequence(pid=7, secret=99)
        assert struct.pack("!II", 7, 99) in seq


# ---------------------------------------------------------------------------
# F-001-14 — SQL log redaction
# ---------------------------------------------------------------------------

class TestLogRedaction:
    def test_string_literals_stripped(self):
        out = _redact_sql_for_log("SELECT * FROM t WHERE email = 'jane@example.com'")
        assert "jane@example.com" not in out
        assert "'?'" in out

    def test_numeric_literals_stripped(self):
        out = _redact_sql_for_log("SELECT * FROM t WHERE ssn = 123456789")
        assert "123456789" not in out

    def test_truncated(self):
        long_sql = "SELECT " + ", ".join(f"col{i}" for i in range(400))
        out = _redact_sql_for_log(long_sql)
        assert len(out) <= proto.MAX_STARTUP_LEN  # bounded well under
        assert out.endswith("…")


@pytest.mark.asyncio
@pytest.mark.parametrize("withheld", [False, True])
async def test_gateway_forwards_the_original_scorecard_statement_once(monkeypatch, withheld):
    import httpx
    from src import router_client
    from src.jdbc import server as gateway

    # The requested aggregate OFFSET survives the owner's cached/live decision.
    # The gateway forwards the statement and encodes its already-shaped rows.
    written = (
        'SELECT kpi_name, COUNT(1) AS n FROM "modelx$KPIs" '
        'WHERE value > 0.2 GROUP BY kpi_name ORDER BY kpi_name LIMIT 1 OFFSET 1'
    )
    values = [dict(KPI_ROWS[0], value=None), KPI_ROWS[1], KPI_ROWS[2],
              dict(KPI_ROWS[0], kpi_name="Revenue", value=99.0)]
    sent, evaluated = [], []
    real_client = httpx.AsyncClient

    async def respond(request):
        import json
        sent.append(json.loads(request.content))
        columns, rows, error = evaluate_kpi_query(sent[-1]["raw_query"], KPI_COLUMNS, values)
        assert error is None
        return httpx.Response(200, json={
            "columns": columns, "rows": rows,
            "kpi_artifact_skip_reason": "default_filters_live" if withheld else None,
        })

    async def session_ok(*args):
        return None

    async def kpis(*args, **kwargs):
        return [{"id": str(i), "name": row["kpi_name"]} for i, row in enumerate(values)]

    async def evaluate(ids, model_id, project_id, tenant, bearer, **kwargs):
        evaluated.append((list(ids), bearer, kwargs.get("persona_id")))
        return {str(i): row for i, row in enumerate(values)}

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: real_client(transport=httpx.MockTransport(respond)))
    monkeypatch.setattr(gateway, "validate_session_upstream", session_ok)
    monkeypatch.setattr(router_client, "get_model_kpis", kpis)
    monkeypatch.setattr(router_client, "evaluate_kpi_batch", evaluate)
    server = PGWireServer()
    server._jwt_token, server._tenant_slug = "jwt", "acme"
    server._table_model_id = {"modelx$KPIs": "modelx"}
    server._table_persona_id = {"modelx$KPIs": "chosen"}
    columns, rows, error = await server._execute_for_extended(written)
    assert error is None
    assert sent[0]["raw_query"] == written
    assert "row_limit" not in sent[0] and "limit" not in sent[0]
    assert sent[0]["persona_id"] == "chosen"
    assert [column[0] for column in columns] == ["kpi_name", "n"]
    assert rows == [["Revenue", "1"]]
    assert evaluated == [], "the gateway never repeats the governed owner evaluation"


@pytest.mark.parametrize("sql", [
    'SELECT * FROM "modelx$KPIs"; SELECT * FROM "modelx$KPIs"',
    'SELECT * FROM "modelx$KPIs" a JOIN "other$KPIs" b ON a.kpi_name = b.kpi_name',
    'SELECT * FROM "modelx$KPIs" WHERE value > \'not-a-number\'',
    'SELECT * FROM "modelx$KPIs" WHERE status = \'1.5\'',
    'SELECT * FROM "modelx$KPIs" WHERE kpi_name > 10',
])
def test_scorecard_refuses_multiple_statements_or_different_relations(sql):
    _columns, rows, error = evaluate_kpi_query(sql, KPI_COLUMNS, KPI_ROWS)
    assert error is not None
    assert rows == []


def test_scorecard_quoted_numeric_comparisons_follow_postgres():
    rows_fixture = [
        {**KPI_ROWS[0], "kpi_name": "Low", "value": 5.0, "target": 10.0, "trend_pct": 0.1},
        {**KPI_ROWS[1], "kpi_name": "High", "value": 20.0, "target": 15.0, "trend_pct": -0.2},
    ]
    s = PGWireServer()
    _, gt_rows, err = evaluate_kpi_query(
        'SELECT kpi_name FROM "modelx$KPIs" WHERE value > \'10\'',
        list(KPI_COLUMNS), rows_fixture,
    )
    assert err is None
    assert gt_rows == [["High"]]

    _, lt_rows, err = evaluate_kpi_query(
        'SELECT kpi_name FROM "modelx$KPIs" WHERE value < \'10\'',
        list(KPI_COLUMNS), rows_fixture,
    )
    assert err is None
    assert lt_rows == [["Low"]]

    _, between_rows, err = evaluate_kpi_query(
        'SELECT kpi_name FROM "modelx$KPIs" WHERE value BETWEEN \'4\' AND \'10\'',
        list(KPI_COLUMNS), rows_fixture,
    )
    assert err is None
    assert between_rows == [["Low"]]


@pytest.mark.parametrize("sql,expected_names", [
    ('SELECT kpi_name FROM "modelx$KPIs" WHERE kpi_name LIKE \'fee%\' ORDER BY kpi_name', [["fee refund"]]),
    ('SELECT kpi_name FROM "modelx$KPIs" WHERE kpi_name LIKE \'Fee%\' ORDER BY kpi_name', [["Fee Income"]]),
    ('SELECT kpi_name FROM "modelx$KPIs" WHERE kpi_name ILIKE \'fee%\' ORDER BY kpi_name', [["Fee Income"], ["fee refund"]]),
])
def test_scorecard_like_is_case_sensitive_and_ilike_is_case_insensitive(sql, expected_names):
    rows_fixture = [
        {**KPI_ROWS[0], "kpi_name": "Fee Income"},
        {**KPI_ROWS[1], "kpi_name": "fee refund"},
        {**KPI_ROWS[2], "kpi_name": "NPS"},
    ]
    s = PGWireServer()
    _, rows, err = evaluate_kpi_query(sql, list(KPI_COLUMNS), rows_fixture)
    assert err is None
    assert rows == expected_names


def test_scorecard_refuses_a_cte_that_would_replace_the_kpi_rows():
    sql = (
        "WITH kpis AS (SELECT 'Fake' AS kpi_name, 999999.99 AS value) "
        'SELECT kpi_name, value FROM "modelx$KPIs"'
    )
    _, rows, err = evaluate_kpi_query(sql, list(KPI_COLUMNS), KPI_ROWS)
    assert err is not None
    assert rows == []


@pytest.mark.parametrize("sql,expected", [
    ('SELECT "modelx$KPIs".kpi_name FROM "modelx$KPIs" '
     'WHERE "modelx$KPIs".value > 1 ORDER BY "modelx$KPIs".kpi_name', [["NPS"]]),
    ('SELECT s."modelx$KPIs".kpi_name FROM s."modelx$KPIs" '
     "WHERE s.\"modelx$KPIs\".kpi_name = 'Churn'", [["Churn"]]),
])
def test_scorecard_table_qualified_columns_resolve(sql, expected):
    _, rows, err = evaluate_kpi_query(sql, list(KPI_COLUMNS), KPI_ROWS)
    assert err is None
    assert rows == expected


@pytest.mark.parametrize("sql,expected", [
    # 08:30 UTC is later than 09:00+01:00 (08:00 UTC); text order says otherwise.
    ("SELECT kpi_name FROM \"modelx$KPIs\" WHERE evaluated_at < '2026-10-16T09:00:00+01:00'", [["Early"]]),
    ("SELECT kpi_name FROM \"modelx$KPIs\" WHERE evaluated_at >= '2026-10-16T09:30:00+01:00' "
     "ORDER BY kpi_name", [["Late"]]),
    ("SELECT kpi_name FROM \"modelx$KPIs\" WHERE evaluated_at = '2026-10-16T04:30:00-04:00'", [["Late"]]),
    ("SELECT kpi_name, evaluated_at FROM \"modelx$KPIs\" "
     "WHERE evaluated_at BETWEEN '2026-10-16 07:00Z' AND '2026-10-16T09:00:00+01:00'",
     [["Early", "2026-10-16T07:30:00+00:00"]]),
])
def test_scorecard_timestamp_filters_compare_instants_across_offsets(sql, expected):
    rows_fixture = [
        {**KPI_ROWS[0], "kpi_name": "Late", "evaluated_at": "2026-10-16T08:30:00+00:00"},
        {**KPI_ROWS[1], "kpi_name": "Early", "evaluated_at": "2026-10-16T07:30:00+00:00"},
    ]
    _, rows, err = evaluate_kpi_query(sql, list(KPI_COLUMNS), rows_fixture)
    assert err is None
    assert rows == expected


def test_scorecard_refuses_an_invalid_timestamp_literal():
    _, rows, err = evaluate_kpi_query(
        "SELECT kpi_name FROM \"modelx$KPIs\" WHERE evaluated_at > 'yesterday'",
        list(KPI_COLUMNS), KPI_ROWS,
    )
    assert err is not None
    assert rows == []
