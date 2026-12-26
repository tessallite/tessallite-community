"""Bug-8288 / Bug-8009 — governed native-pivot KPI status + parse-fallback visibility.

Bug-8288 (MEDIUM): a native Excel pivot "Status" checkbox binds the MDSCHEMA_KPIS
``KPI_STATUS`` member DIRECTLY (its MDX carries no ``KPIStatus()`` token). When that
member was the raw VALUE member, the pivot showed the raw business number instead of
the governed -1/0/1 RAG verdict. The catalogue publishes a stable property member. Execute resolves that member
through the model service for the coordinate requested by the PivotTable.

Bug-8009 (HIGH, F-002-02): the structured MDX parser is advisory for a normal SELECT;
a tree-sitter syntax error or a missing parser silently fell back to the regex
translator. The fix surfaces that fallback as a client-visible SOAP <Warning> so a
fallback interpretation is never mistaken for a fully-parsed answer.

Test escape: rowset content and the member-function interception were pinned, but no
test asserted the NATIVE-pivot metadata member is governed, nor that a parse fallback
is disclosed. Guard: the assertions below. Tier: T1 (producer/consumer contract).
"""
from __future__ import annotations

import json
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from defusedxml import ElementTree as ET
from sqlglot import exp, parse_one

from shared.semantic.kpi_catalogue import native_kpi_metadata

from src.dax import kpi_member_functions, mdschema
from src.dax import xmla_server
from src.dax.member_uname import canonical_member_uname


_MEASURES = [
    {"id": "m-fee", "name": "fee_amount", "default_agg": "sum"},
]

# KPI "aa": value=fee_amount, static goal 10000 (verdict basis), higher is better.
_KPI_AA = {
    "id": "kpi-aa",
    "name": "aa",
    "display_name": "aa",
    "value_measure_id": "m-fee",
    "target_type": "static",
    "target_value": 10000.0,
    "direction": "higher_is_better",
    "status_expression": None,
}


# ---------------------------------------------------------------------------
# Bug-8288 — synthetic governed status support member (catalogue surface)
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Bug-8288 — Execute path resolves the synthetic member to the governed verdict
# ---------------------------------------------------------------------------

def _query_result(columns, rows):
    return {
        "columns": columns, "rows": rows, "truncated": False,
        "executed_deployed_version_id": "v1", "executed_deploy_epoch": 1,
    }


def _member_result(dimension, values):
    return _query_result([dimension], [{dimension: value} for value in values])


def _selects_only(sql, dimension):
    projections = parse_one(sql, read="postgres").expressions
    return len(projections) == 1 and isinstance(projections[0], exp.Column) and projections[0].name == dimension


def _make_fakes(governed, rows=None, capture=None):
    async def fake_resolve_model_id(catalog, tenant_slug, jwt_token):
        xmla_server._remember_model_slug("model-1", {"slug": "m"})
        return "model-1", "project-1", None, None

    async def fake_get_model_measures(model_id, tenant_slug, jwt_token, **kw):
        return list(_MEASURES)

    async def fake_get_model_dimensions(model_id, tenant_slug, jwt_token, **kw):
        return [{"id": "d1", "name": "Region"}]

    async def fake_get_model_hierarchies(model_id, tenant_slug, jwt_token, **kw):
        return []

    async def fake_get_model_named_sets(*a, **kw):
        return []

    async def fake_get_model_kpis(model_id, tenant_slug, jwt_token, **kw):
        return [dict(_KPI_AA)]

    async def fake_execute_query(sql, model_id, tenant_slug, jwt_token,
                                 protocol="dax", **_kwargs):
        if capture is not None:
            capture.append(sql)
        if _selects_only(sql, "Region"):
            return _member_result("Region", ("APAC", "EMEA", "LATAM"))
        return _query_result(
            ["fee_amount"], rows if rows is not None else [{"fee_amount": 2753735.21}],
        )

    return {
        "_resolve_model_id": fake_resolve_model_id,
        "get_model_measures": fake_get_model_measures,
        "get_model_dimensions": fake_get_model_dimensions,
        "get_model_hierarchies": fake_get_model_hierarchies,
        "get_model_named_sets": fake_get_model_named_sets,
        "get_model_kpis": fake_get_model_kpis,
        "execute_query": fake_execute_query,
    }


async def _run_execute(
    statement, governed, monkeypatch, capture=None, rows=None, batch=None,
    proved_kpis=None, raw_measures=None, execute=None,
):
    fakes = _make_fakes(governed, rows=rows, capture=capture)
    if execute is not None:
        fakes["execute_query"] = execute
    if proved_kpis is not None:
        fakes["get_model_kpis"] = AsyncMock(return_value=proved_kpis)
    if raw_measures is not None:
        fakes["get_model_measures"] = AsyncMock(return_value=raw_measures)
    for name, fn in fakes.items():
        monkeypatch.setattr(xmla_server, name, fn)
    mock_eval = AsyncMock(return_value=governed)
    monkeypatch.setattr(xmla_server, "evaluate_kpi_governed", mock_eval)
    monkeypatch.setattr(xmla_server, "evaluate_kpi_batch", batch or AsyncMock(
        return_value={_KPI_AA["id"]: governed},
    ))

    resp = await _execute_native_statement(statement)
    body = resp.body.decode("utf-8") if isinstance(resp.body, bytes) else str(resp.body)
    return body, mock_eval


async def _execute_native_statement(statement):
    execute_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body>
    <Execute xmlns="urn:schemas-microsoft-com:xml-analysis">
      <Command><Statement>{statement}</Statement></Command>
      <Properties><PropertyList><Catalog>m</Catalog></PropertyList></Properties>
    </Execute>
  </soap:Body>
</soap:Envelope>"""
    root = ET.fromstring(execute_xml)
    method_el = xmla_server._find_method(root)
    return await xmla_server._handle_execute(
        method_el, tenant_slug="demo", jwt_token="tok", session_id="sid-8288",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("allowed", [True, False])
async def test_synthetic_goal_uses_only_model_service_proved_kpis(monkeypatch, allowed):
    """Bug-11942: retaining translation metadata cannot supply a goal grant."""
    capture = []
    body, evaluation = await _run_execute(
        "SELECT {[Measures].[__tessallite_kpi__kpi-aa_goal]} ON COLUMNS FROM [m]",
        {}, monkeypatch, capture=capture,
        proved_kpis=[dict(_KPI_AA)] if allowed else [],
    )
    evaluation.assert_not_awaited()
    if allowed:
        assert "Fault" not in body
        assert ">10000.0<" in body
        assert capture == []
    else:
        assert ">10000.0<" not in body
        assert "unavailable in this cube" in body
        assert capture == []


@pytest.mark.asyncio
async def test_execute_status_member_resolves_governed_verdict(monkeypatch):
    """A native pivot binding [Measures].[__tessallite_kpi__kpi-aa_status] alongside the value member
    resolves the status cell to the governed -1/0/1, NOT the raw value. The status
    member is dropped from the SQL (a constant), and the governed authority is
    consulted."""
    for verdict in (-1, 0, 1):
        capture: list[str] = []
        body, mock_eval = await _run_execute(
            "SELECT {[Measures].[__tessallite_kpi__kpi-aa_status], [Measures].[fee_amount]} "
            "ON COLUMNS FROM [m]",
            {"value": 2753735.21, "status": verdict},
            monkeypatch,
            capture=capture,
        )
        assert "Fault" not in body, body
        # Governed authority consulted (revert guard: without the fix the member
        # would go to SQL and evaluate_kpi_governed would never be called).
        mock_eval.assert_awaited_once()
        # The synthetic status member is NOT sent to the SQL router.
        assert all("__tessallite_kpi__kpi-aa_status" not in s for s in capture), capture
        # The governed verdict appears in the response cells.
        assert f">{verdict}<" in body or f'>{verdict}.' in body, body


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["scored", "failed", "no_data", "restricted"])
async def test_execute_status_only_single_cell_respects_governed_outcome(monkeypatch, outcome):
    result = {"value": None, "status": None, "evaluation_failed": False, "status_label": "No Data"}
    if outcome in ("scored", "failed"):
        result.update(value=25, status=1, status_label="On Track", evaluation_failed=outcome == "failed")
    if outcome == "failed":
        result["evaluation_failure_reason"] = "The KPI's source is unavailable (https://kpi-source.invalid/)."
    if outcome == "restricted":
        result.update(row_security_restricted=True, composite_status="restricted", status_label="Restricted")
    body, mock_eval = await _run_execute(
        "SELECT {[Measures].[__tessallite_kpi__kpi-aa_status]} ON COLUMNS FROM [m]",
        result,
        monkeypatch,
        rows=[],
    )
    mock_eval.assert_awaited_once()
    root = ET.fromstring(body)
    if outcome == "failed":
        assert root.findtext(".//{*}faultcode") == xmla_server.XMLA_SERVER_FAULT_CODE
        assert "The KPI's source is unavailable" in root.findtext(".//{*}faultstring")
        assert "kpi-source.invalid" not in body
        assert root.find(".//{*}CellData") is None
    else:
        assert root.find(".//{*}Fault") is None, body
        cell, = root.findall(".//{*}CellData/{*}Cell/{*}Value")
        if outcome == "scored":
            assert float(cell.text) == 1
        else:
            assert cell.get("{http://www.w3.org/2001/XMLSchema-instance}nil") == "true"


@pytest.mark.asyncio
@pytest.mark.parametrize("status_kind, status_value", [("unsupported", None), ("literal", -1)])
async def test_projected_custom_status_is_independent_of_value_and_goal(monkeypatch, status_kind, status_value):
    parent = {"id": "composite", "name": "Composite score", "kpi_type": "composite"}
    kpi = {
        **_KPI_AA,
        "parent_kpi_id": parent["id"],
        "native_metadata": {
            "value_measure_id": "m-fee",
            "value_governed": True,
            "status_kind": status_kind,
            "status_value": status_value,
        },
    }
    catalogue, = mdschema._rows_kpis("m", [kpi, parent], _MEASURES)
    assert catalogue["KPI_PARENT_KPI_NAME"] == ""
    body, evaluator = await _run_execute(
        "SELECT {" + ", ".join(catalogue[f"KPI_{prop}"] for prop in ("VALUE", "GOAL", "STATUS"))
        + "} ON COLUMNS FROM [m]",
        {"value": 37, "target": 10000, "status": 1}, monkeypatch, rows=[], proved_kpis=[kpi, parent],
    )
    evaluator.assert_awaited_once()
    root = ET.fromstring(body)
    assert root.find(".//{*}Fault") is None, body
    value, goal, status = root.findall(".//{*}CellData/{*}Cell/{*}Value")
    assert float(value.text) == 37
    assert float(goal.text) == 10000
    if status_kind == "unsupported":
        assert "select a KPI with a supported status" in status.findtext(".//{*}Description")
    else:
        assert float(status.text) == -1


@pytest.mark.asyncio
@pytest.mark.parametrize(("trend", "collision", "status_label"), [
    (-1, True, None), (0, False, None), (1, False, None), (None, False, "No Data"),
    (None, False, "Evaluation failed — check KPI expression and model scope"),
    (None, False, "Time-intelligence evaluation failed — The KPI's time dimension has conflicting calendar rules."),
])
async def test_discovered_trend_member_returns_governed_cell(monkeypatch, trend, collision, status_label):
    kpi = dict(_KPI_AA, display_name="Revenue", trend_expression="IIF(1=1,0,1)")
    raw_measures = list(_MEASURES)
    if collision:
        raw_measures.append({"id": "m-hidden", "name": "AA Trend", "is_hidden": True})
        monkeypatch.setattr(xmla_server, "get_model_field_surface", AsyncMock(return_value={
            "measures": {"m-fee"}, "dimensions": {"d1"}, "hierarchies": set(),
        }))
    row, = mdschema._rows_kpis("m", [kpi], _MEASURES)
    assert row["KPI_TREND_GRAPHIC"] == "Standard Arrow"

    source_queries: list[str] = []
    body, evaluation = await _run_execute(
        f'SELECT {{{row["KPI_TREND"]}}} ON COLUMNS FROM [m]',
        {"trend": trend, "status": 1 if trend is not None else None, "status_label": status_label},
        monkeypatch,
        capture=source_queries,
        proved_kpis=[kpi],
        raw_measures=raw_measures,
    )
    evaluation.assert_awaited_once()
    assert evaluation.call_args.kwargs["kpi_id"] == kpi["id"]
    assert source_queries == []
    root = ET.fromstring(body)
    if status_label and status_label.startswith(("Evaluation failed", "Time-intelligence evaluation failed")):
        assert root.findtext(".//{*}faultcode") == xmla_server.XMLA_SERVER_FAULT_CODE
        assert "Governed evaluation failed for KPI 'aa'" in root.findtext(".//{*}faultstring")
        # The owner's refusal reaches the client (constitution 1.30, Bug-15919).
        assert status_label in root.findtext(".//{*}faultstring")
        assert root.find(".//{*}CellData") is None
        return
    cell, = root.findall(".//{*}CellData/{*}Cell/{*}Value")
    if trend is None:
        assert cell.attrib["{http://www.w3.org/2001/XMLSchema-instance}nil"] == "true"
    else:
        assert float(cell.text) == trend


async def _discover_kpi_rows(rowset, extra_restrictions=""):
    discover = ET.fromstring(f"""
        <Discover xmlns="urn:schemas-microsoft-com:xml-analysis">
          <RequestType>{rowset}</RequestType>
          <Restrictions><RestrictionList>{extra_restrictions}</RestrictionList></Restrictions>
          <Properties><PropertyList><Catalog>m</Catalog></PropertyList></Properties>
        </Discover>
    """)
    response = await xmla_server._handle_discover(discover, "demo", "tok")
    root = ET.fromstring(response.body)
    assert root.find(".//{*}Fault") is None, response.body
    return [
        {column.tag.rsplit("}", 1)[-1]: column.text for column in row}
        for row in root.findall(".//{*}row")
    ]


@pytest.mark.parametrize("axis", ("[Published Measures]", "Head({{{address}}}, 1)", "{expression}"))
async def test_ordinary_measure_identity_survives_set_expansion(monkeypatch, axis):
    measure = {"id": "sales-status", "name": "Sales Status", "default_agg": "sum"}
    fakes = _make_fakes({})
    fakes.update(
        get_model_measures=AsyncMock(return_value=[*_MEASURES, measure]),
        get_model_named_sets=AsyncMock(return_value=[{
            "name": "Published Measures", "expression": "{[Measures].[Sales Status]}",
        }]),
        list_all_models_for_tenant=AsyncMock(return_value=[]),
    )

    async def query(sql, **_scope):
        assert '"Sales Status"' in sql
        return {"columns": ["Sales Status"], "rows": [{"Sales Status": 73}]}

    fakes["execute_query"] = query
    for name, fn in fakes.items():
        monkeypatch.setattr(xmla_server, name, fn)

    rows = await _discover_kpi_rows("MDSCHEMA_MEASURES")
    address = next(row["MEASURE_UNIQUE_NAME"] for row in rows if row["MEASURE_CAPTION"] == "Sales Status")
    published, = await _discover_kpi_rows("MDSCHEMA_SETS")
    selection = axis.format(address=address, expression=published["EXPRESSION"])
    response = await _execute_native_statement(f"SELECT {selection} ON 0 FROM [m]")
    root = ET.fromstring(response.body)
    assert root.find(".//{*}Fault") is None, root.findtext(".//faultstring")
    assert root.find(".//{*}Axis[@name='Axis0']//{*}UName").text == address
    assert float(root.find(".//{*}CellData/{*}Cell/{*}Value").text) == 73

    response = await _execute_native_statement(
        "SELECT {[Published Measures], [Measures].[Sales Status]} ON 0 FROM [m]",
    )
    assert b"reselect the intended KPI" in response.body


@pytest.mark.parametrize("sliced", [False, True])
async def test_published_kpi_values_and_goals_keep_each_business_population(monkeypatch, sliced):
    filter_kpi = dict(
        _KPI_AA, name="EMEA bookings", expression='measure("fee_amount")',
        business_definition={
            "builder": "business_kpi", "version": 1,
            "formula": {"type": "single_measure", "measure_id": "m-fee"},
            "filters": [{"dimension_id": "d1", "operator": "eq", "value": "EMEA"}],
        },
        target_type="measure", target_measure_id="m-target",
    )
    window_kpi = dict(
        filter_kpi, id="kpi-recent", name="Recent bookings",
        expression='sum(measure("fee_amount"))', target_expression='measure("target")',
        target_measure_id=None,
        business_definition={
            "builder": "business_kpi", "version": 1,
            "formula": {"type": "single_measure", "measure_id": "m-fee", "aggregation": "sum"},
            "time_window": {"preset": "last_30_days", "dimension_id": "d2"},
        },
    )
    target = {"id": "m-target", "name": "target", "default_agg": "sum"}
    source_queries: list[str] = []
    fakes = _make_fakes({}, capture=source_queries)
    fakes.update(
        get_model_measures=AsyncMock(return_value=[*_MEASURES, target]),
        get_model_dimensions=AsyncMock(return_value=[
            {"id": "d1", "name": "Region"}, {"id": "d2", "name": "Booked Date", "is_time_dim": True},
        ]),
        get_model_kpis=AsyncMock(return_value=[filter_kpi, window_kpi]),
        list_all_models_for_tenant=AsyncMock(return_value=[]),
    )
    for name, func in fakes.items():
        monkeypatch.setattr(xmla_server, name, func)

    async def evaluate(*, kpi_id, **_scope):
        return {"value": 31.25, "target": 50} if kpi_id == filter_kpi["id"] else {"value": 89, "target": 100}

    async def evaluate_slice(kpi_ids, *, filters, **_scope):
        assert filters == [{"dimension_id": "d1", "operator": "eq", "value": "EMEA"}]
        results = {
            filter_kpi["id"]: {"value": 31.25, "target": 50},
            window_kpi["id"]: {"value": 19, "target": 25},
        }
        return {kpi_id: results[kpi_id] for kpi_id in kpi_ids}

    monkeypatch.setattr(xmla_server, "evaluate_kpi_governed", evaluate)
    monkeypatch.setattr(xmla_server, "evaluate_kpi_batch", evaluate_slice)
    rows = await _discover_kpi_rows("MDSCHEMA_KPIS")
    members = [row[property_name] for row in rows for property_name in ("KPI_VALUE", "KPI_GOAL")]
    slicer = " WHERE ([Region].[Region].[EMEA])" if sliced else ""
    response = await _execute_native_statement("SELECT {" + ", ".join(members) + "} ON 0 FROM [m]" + slicer)
    root = ET.fromstring(response.body)
    assert root.find(".//{*}Fault") is None, response.body
    assert [member.text for member in root.findall(".//{*}Axis[@name='Axis0']//{*}UName")] == members
    values = root.findall(".//{*}CellData/{*}Cell/{*}Value")
    assert [float(value.text) for value in values] == ([31.25, 50, 19, 25] if sliced else [31.25, 50, 89, 100])
    assert bool(source_queries) == sliced
    assert all(_selects_only(sql, "Region") for sql in source_queries)


@pytest.mark.parametrize(("dimension_axis", "format_token", "format_custom", "unit", "catalogue_format",
                          "formatted", "cell_formats"), [
    (1, "currency_k", None, "booked", '"€"#,##0.00" booked"',
     ["€12.50 booked", "€2.0K booked", "€3.0M booked", "€-4.0B booked"],
     ['"€"#,##0.00" booked"', '"€"#,##0,.0"K booked"', '"€"#,##0,,.0"M booked"',
      '"€"#,##0,,,.0"B booked";"€"-#,##0,,,.0"B booked"']),
    (0, "custom", "{:,.3f}/period", "units", '#,##0.000"/period units"',
     ["12.500/period units", "3,000,000.000/period units",
      "2,000.000/period units", "-4,000,000,000.000/period units"],
     ['#,##0.000"/period units"'] * 4),
    (1, "custom", ",.1f", "hrs", '#,##0.0" hrs"',
     ["12.5 hrs", "2,000.0 hrs", "3,000,000.0 hrs", "-4,000,000,000.0 hrs"], ['#,##0.0" hrs"'] * 4),
    (1, "custom", "{:.2e}", None, "0.00E+00",
     ["1.25e+01", "2.00e+03", "3.00e+06", "-4.00e+09"], ["0.00E+00"] * 4),
    (1, "custom", "{:.3g}", None, "General",
     ["12.5", "2e+03", "3e+06", "-4e+09"], ["0.0", "0E+00", "0E+00", "0E+00"]),
    (1, "custom", "Reading: {:.3g}", "kg", '"Reading: "General" kg"',
     ["Reading: 12.5 kg", "Reading: 2e+03 kg", "Reading: 3e+06 kg", "Reading: -4e+09 kg"],
     ['"Reading: "0.0" kg"', '"Reading: "0E+00" kg"', '"Reading: "0E+00" kg"',
      '"Reading: "0E+00" kg";"Reading: "-0E+00" kg"']),
])
async def test_scoped_kpi_cells_follow_the_coordinate_on_either_axis(
    monkeypatch, dimension_axis, format_token, format_custom, unit, catalogue_format, formatted, cell_formats,
):
    """The native value and goal carry the same numeric format and unit (Bug-14203, Bug-14204, Bug-18508)."""
    kpi = dict(
        _KPI_AA, expression='measure("fee_amount")', business_definition={"builder": "business_kpi"},
        target_type="measure", target_measure_id="m-target",
        format_token=format_token, format_custom=format_custom, unit_label=unit,
    )
    fakes = _make_fakes({})
    fakes.update(
        get_model_measures=AsyncMock(return_value=[
            dict(_MEASURES[0], display_currency="EUR"),
            {"id": "m-target", "name": "target", "default_agg": "sum", "display_currency": "EUR"},
        ]),
        get_model_dimensions=AsyncMock(return_value=[
            {"id": "d1", "name": "Region"}, {"id": "d2", "name": "Segment"},
        ]),
        get_model_kpis=AsyncMock(return_value=[kpi]),
        list_all_models_for_tenant=AsyncMock(return_value=[{"id": "model-1", "display_currency": "USD"}]),
    )
    for name, function in fakes.items():
        monkeypatch.setattr(xmla_server, name, function)

    async def query(sql, **_scope):
        if _selects_only(sql, "Segment"):
            return _member_result("Segment", ("Commercial", "Retail"))
        if _selects_only(sql, "Region") and '"Segment"' not in sql:
            return _member_result("Region", ("East", "West"))
        assert '"Segment"' in sql and "Retail" in sql
        assert '"fee_amount"' not in sql and '"target"' not in sql
        return _member_result("Region", ("East", "West"))

    async def evaluate(kpi_ids, *, filters, **_scope):
        assert kpi_ids == [kpi["id"]]
        coordinates = {item["dimension_id"]: item["value"] for item in filters}
        assert coordinates.pop("d2") == "Retail"
        results = {"East": {"value": 12.5, "target": 2_000}, "West": {"value": 3_000_000, "target": -4_000_000_000}}
        return {kpi["id"]: results[coordinates["d1"]]}

    monkeypatch.setattr(xmla_server, "execute_query", query)
    monkeypatch.setattr(xmla_server, "evaluate_kpi_batch", evaluate)
    published, = await _discover_kpi_rows("MDSCHEMA_KPIS")
    members = [published["KPI_VALUE"], published["KPI_GOAL"]]
    catalogue = {row["MEASURE_UNIQUE_NAME"]: row for row in await _discover_kpi_rows("MDSCHEMA_MEASURES")}
    assert [catalogue[member]["DEFAULT_FORMAT_STRING"] for member in members] == [catalogue_format] * 2
    cell_axis = "{" + ",".join(members) + "}"
    dimension = "{[Region].[Region].Members}"
    response = await _execute_native_statement(
        f"SELECT {cell_axis} ON {1 - dimension_axis}, {dimension} ON {dimension_axis}"
        " FROM [m] WHERE ([Segment].[Segment].[Retail])"
        " CELL PROPERTIES VALUE, FORMATTED_VALUE, FORMAT_STRING"
    )
    root = ET.fromstring(response.body)
    assert root.find(".//{*}Fault") is None, response.body
    assert [node.text for node in root.findall(f".//{{*}}Axis[@name='Axis{dimension_axis}']//{{*}}Caption")] == [
        "East", "West",
    ]
    expected = [12.5, 2_000, 3_000_000, -4_000_000_000]
    if dimension_axis == 0:
        expected[1], expected[2] = expected[2], expected[1]
    cells = root.findall(".//{*}CellData/{*}Cell")
    assert [float(cell.findtext("{*}Value")) for cell in cells] == expected
    assert [cell.findtext("{*}FmtValue") for cell in cells] == formatted
    assert [cell.findtext("{*}FormatString") for cell in cells] == cell_formats


@pytest.mark.parametrize("target_type", ["expression", "prior_period"])
async def test_governed_target_is_a_resolvable_pivot_member(monkeypatch, target_type):
    kpi = dict(
        _KPI_AA, target_type=target_type, target_expression='measure("fee_amount") * 0.9',
        expression='measure("fee_amount")', format_token="percent",
    )
    calls = []

    async def evaluate(*, kpi_id, **_scope):
        calls.append(kpi_id)
        return {"value": 0.6, "target": 0.457, "status": 1}

    fakes = _make_fakes({})
    fakes.update(
        get_model_kpis=AsyncMock(return_value=[kpi]),
        evaluate_kpi_governed=evaluate,
        list_all_models_for_tenant=AsyncMock(return_value=[]),
    )
    for name, function in fakes.items():
        monkeypatch.setattr(xmla_server, name, function)

    published, = await _discover_kpi_rows("MDSCHEMA_KPIS")
    goal = published["KPI_GOAL"]
    measures = {row["MEASURE_UNIQUE_NAME"]: row for row in await _discover_kpi_rows("MDSCHEMA_MEASURES")}
    caption = measures[goal]["MEASURE_CAPTION"]

    async def probe(address):
        response = await _execute_native_statement(
            f"WITH MEMBER [Measures].[identity] AS 'StrToMember(\"{address}\").UniqueName' "
            "SELECT {[Measures].[identity]} ON 0 FROM [m]"
        )
        root = ET.fromstring(response.body)
        assert root.find(".//{*}Fault") is None, response.body
        return root.findtext(".//{*}CellData/{*}Cell/{*}Value")

    assert await probe(goal) == goal
    assert await probe(caption) == goal
    assert calls == []

    response = await _execute_native_statement(f"SELECT {{{goal}}} ON 0 FROM [m]")
    root = ET.fromstring(response.body)
    assert root.find(".//{*}Fault") is None, response.body
    assert float(root.findtext(".//{*}CellData/{*}Cell/{*}Value")) == 0.457
    assert root.findtext(".//{*}CellData/{*}Cell/{*}FmtValue") == "45.7%"
    assert calls == [kpi["id"]]
    fakes["get_model_kpis"].return_value = []
    assert not await probe(goal)
    assert not await probe(caption)
    assert calls == [kpi["id"]]


@pytest.mark.asyncio
async def test_native_support_members_resolve_across_rowsets_and_publications(monkeypatch):
    other_kpi = dict(_KPI_AA, id="kpi-other", name="other", target_value=20)
    kpis = [_KPI_AA, other_kpi]
    physical_measures = list(_MEASURES)
    fakes = _make_fakes({})
    async def deployed_metadata(**_scope):
        return list(physical_measures), [{"id": "d1", "name": "Region"}], []

    fakes["_load_model_metadata_cached"] = deployed_metadata
    fakes["get_model_kpis"] = AsyncMock(return_value=kpis)
    fakes["list_all_models_for_tenant"] = AsyncMock(return_value=[])
    for name, fn in fakes.items():
        monkeypatch.setattr(xmla_server, name, fn)

    rows = await _discover_kpi_rows("MDSCHEMA_KPIS")
    by_kpi = {row["KPI_NAME"]: row for row in rows}
    properties = ("KPI_GOAL", "KPI_STATUS", "KPI_TREND")
    saved_members = [by_kpi[kpi["name"]][prop] for kpi in kpis for prop in properties]
    assert len(set(saved_members)) == 6

    # An ordinary publication can use the KPI's display caption as its measure name.
    physical_measures.append({"id": "new", "name": "aa Trend", "default_agg": "sum"})
    measures = {
        row["MEASURE_UNIQUE_NAME"]: row for row in await _discover_kpi_rows("MDSCHEMA_MEASURES")
    }
    for member in saved_members:
        assert measures[member]["MEASURE_IS_VISIBLE"] == "false"
        member_rows = await _discover_kpi_rows(
            "MDSCHEMA_MEMBERS", f"<MEMBER_UNIQUE_NAME>{member}</MEMBER_UNIQUE_NAME>",
        )
        assert [row["MEMBER_UNIQUE_NAME"] for row in member_rows] == [member]
    assert measures["[Measures].[aa Trend]"]["MEASURE_IS_VISIBLE"] == "true"

    async def evaluate(*, kpi_id, **_scope):
        return {"status": 1, "trend": -1} if kpi_id == _KPI_AA["id"] else {"status": -1, "trend": 0}

    capture = []
    monkeypatch.setattr(
        xmla_server, "execute_query", _make_fakes({}, capture=capture)["execute_query"],
    )
    monkeypatch.setattr(xmla_server, "evaluate_kpi_governed", evaluate)
    resp = await _execute_native_statement("SELECT {[Measures].[aa Status]} ON COLUMNS FROM [m]")
    assert ET.fromstring(resp.body).find(".//{*}Fault") is not None
    assert b"reselect the intended KPI" in resp.body
    assert b"CUBEKPIMEMBER" in resp.body

    other_kpi["display_name"] = "aa"
    physical_measures.append({"id": "ordinary-goal", "name": "aa Goal", "default_agg": "sum"})
    ordinary = "[Measures].[__tessallite_measure__ordinary-goal:aa Goal]"
    measures = {
        row["MEASURE_UNIQUE_NAME"]: row for row in await _discover_kpi_rows("MDSCHEMA_MEASURES")
    }
    assert measures[ordinary]["MEASURE_IS_VISIBLE"] == "true"
    assert measures[ordinary]["MEASURE_CAPTION"] == "aa Goal"
    assert "[Measures].[aa Goal]" not in measures
    member_rows = await _discover_kpi_rows(
        "MDSCHEMA_MEMBERS", f"<MEMBER_UNIQUE_NAME>{ordinary}</MEMBER_UNIQUE_NAME>",
    )
    assert [row["MEMBER_UNIQUE_NAME"] for row in member_rows] == [ordinary]
    async def query_ordinary_measure(sql, **_scope):
        capture.append(sql)
        return {"columns": ["aa Goal"], "rows": [{"aa Goal": 73}]}

    monkeypatch.setattr(xmla_server, "execute_query", query_ordinary_measure)
    resp = await _execute_native_statement("SELECT {[Measures].[aa Goal]} ON COLUMNS FROM [m]")
    assert b"reselect the intended KPI" in resp.body
    assert capture == []

    resp = await _execute_native_statement(f"SELECT {{{ordinary}}} ON COLUMNS FROM [m]")
    root = ET.fromstring(resp.body)
    cell, = root.findall(".//{*}CellData/{*}Cell/{*}Value")
    assert root.find(".//{*}Axis[@name='Axis0']//{*}UName").text == ordinary
    assert float(cell.text) == 73
    sql, = capture
    assert '"aa Goal"' in sql
    capture.clear()

    physical_measures.append({"id": "different-goal", "name": "aa Goal ", "default_agg": "sum"})
    altered_address = ordinary[:-1] + " ]"
    response = await _execute_native_statement(f"SELECT {{{altered_address}}} ON COLUMNS FROM [m]")
    assert b"ordinary measure is unavailable" in response.body
    assert capture == []

    replacements = {row["KPI_NAME"]: row for row in await _discover_kpi_rows("MDSCHEMA_KPIS")}
    for kpi, cells in zip(kpis, ([10000.0, 1, -1], [20, -1, 0])):
        requested = [replacements[kpi["name"]][prop] for prop in properties]
        assert requested == [by_kpi[kpi["name"]][prop] for prop in properties]
        statement = "SELECT {" + ", ".join(requested) + "} ON COLUMNS FROM [m]"
        resp = await _execute_native_statement(statement)
        values = ET.fromstring(resp.body).findall(".//{*}CellData/{*}Cell/{*}Value")
        assert [float(cell.text) for cell in values] == cells, resp.body
    assert capture == []

    # A collision in the reserved namespace cannot turn a saved KPI reference into SQL.
    member = saved_members[2]
    physical_measures.append({"id": "reserved", "name": member.split(".[", 1)[1][:-1].upper()})
    assert not await _discover_kpi_rows(
        "MDSCHEMA_MEMBERS", f"<MEMBER_UNIQUE_NAME>{member}</MEMBER_UNIQUE_NAME>",
    )
    assert "unavailable in this cube" in (
        await _execute_native_statement(f"SELECT {{{member}}} ON COLUMNS FROM [m]")
    ).body.decode()
    assert capture == []

    reserved_caption = physical_measures[-1]["name"]
    bare_caption = "__tessallite_kpi__forecast"
    physical_measures.append({"id": "forecast", "name": bare_caption, "default_agg": "sum"})
    measures = await _discover_kpi_rows("MDSCHEMA_MEASURES")
    addresses = {row["MEASURE_CAPTION"]: row["MEASURE_UNIQUE_NAME"] for row in measures}

    async def query_reserved_measure(sql, **_scope):
        value_by_measure = {reserved_caption: 42, bare_caption: 37}
        name, = [name for name in value_by_measure if f'"{name}"' in sql]
        return {"columns": [name], "rows": [{name: value_by_measure[name]}]}

    monkeypatch.setattr(xmla_server, "execute_query", query_reserved_measure)
    ordinary = addresses[reserved_caption]
    response = await _execute_native_statement(f"SELECT {{{ordinary}}} ON 0 FROM [m]")
    root = ET.fromstring(response.body)
    assert root.find(".//{*}Axis[@name='Axis0']//{*}UName").text == ordinary
    assert float(root.findtext(".//{*}CellData/{*}Cell/{*}Value")) == 42

    monkeypatch.setattr(xmla_server, "get_model_named_sets", AsyncMock(return_value=[{
        "name": "Reserved Measures", "expression": f"{{[Measures].{bare_caption}}}",
    }]))
    published, = await _discover_kpi_rows("MDSCHEMA_SETS")
    response = await _execute_native_statement(f'SELECT {published["EXPRESSION"]} ON 0 FROM [m]')
    root = ET.fromstring(response.body)
    assert root.find(".//{*}Axis[@name='Axis0']//{*}UName").text == addresses[bare_caption]
    assert float(root.findtext(".//{*}CellData/{*}Cell/{*}Value")) == 37


@pytest.mark.asyncio
async def test_a_kpi_caption_never_addresses_a_member_or_a_measure_in_its_place(monkeypatch):
    project_id, model_id, first_id, second_id = (str(UUID(int=n)) for n in range(1, 5))
    renamed = dict(_KPI_AA, id=first_id, name="new-name", display_name="New caption")
    other = dict(_KPI_AA, id=second_id, name="other", display_name="Old caption")
    kpis = [renamed, other]
    measure_collision = {"id": "ordinary", "name": "Reused Goal", "default_agg": "sum"}
    measures = [*_MEASURES, measure_collision]
    connected_model = model_id

    async def resolve_model(catalog, tenant_slug, jwt_token):
        xmla_server._remember_model_slug(connected_model, {"slug": "m"})
        return connected_model, project_id, None, None

    capture = []
    fakes = _make_fakes({}, capture=capture)
    fakes.update(
        _resolve_model_id=resolve_model,
        _load_model_metadata_cached=AsyncMock(return_value=(measures, [], [])),
        get_model_kpis=AsyncMock(return_value=kpis),
        list_all_models_for_tenant=AsyncMock(return_value=[]),
    )
    for name, fn in fakes.items():
        monkeypatch.setattr(xmla_server, name, fn)

    async def evaluate(*, kpi_id, **_scope):
        if kpi_id == first_id:
            return {"target": 412.5, "status": 1}
        return {"target": 20, "status": -1}

    evaluation = AsyncMock(side_effect=evaluate)
    monkeypatch.setattr(xmla_server, "evaluate_kpi_governed", evaluation)
    async def values(statement):
        response = await _execute_native_statement(statement)
        root = ET.fromstring(response.body)
        assert root.find(".//{*}Fault") is None, response.body
        return root, root.findall(".//{*}CellData/{*}Cell/{*}Value")

    for name in ("Old caption Goal", "Old caption Status", "Reused Goal"):
        response = await _execute_native_statement(f"SELECT {{[Measures].[{name}]}} ON COLUMNS FROM [m]")
        assert b"reselect the intended KPI" in response.body
    assert not await _discover_kpi_rows(
        "MDSCHEMA_MEMBERS", "<MEMBER_UNIQUE_NAME>[Measures].[Reused Goal]</MEMBER_UNIQUE_NAME>",
    )

    other.update(value_measure_id=measure_collision["id"], target_type="measure",
                 target_measure_id=measure_collision["id"])
    original_address = "__tessallite_measure__ordinary:Reused Goal"
    occupant_name = original_address.upper()
    measures.append({"id": "occupant", "name": occupant_name, "default_agg": "sum"})
    published_other = next(row for row in await _discover_kpi_rows("MDSCHEMA_KPIS")
                           if row["KPI_NAME"] == other["name"])
    ordinary = published_other["KPI_VALUE"]
    assert ordinary and ordinary.casefold() != f"[measures].[{original_address}]".casefold()
    assert published_other["KPI_GOAL"] == ordinary
    rows = await _discover_kpi_rows("MDSCHEMA_MEASURES")
    assert any(row["MEASURE_UNIQUE_NAME"] == ordinary for row in rows)
    occupant = next(row["MEASURE_UNIQUE_NAME"] for row in rows if row["MEASURE_CAPTION"] == occupant_name)
    assert occupant.casefold() != f"[measures].[{original_address}]".casefold()
    rows = await _discover_kpi_rows(
        "MDSCHEMA_MEMBERS", f"<MEMBER_UNIQUE_NAME>{ordinary}</MEMBER_UNIQUE_NAME>",
    )
    assert [row["MEMBER_UNIQUE_NAME"] for row in rows] == [ordinary]

    async def execute_ordinary(sql, **_scope):
        if f'"{occupant_name}"' in sql:
            return {"columns": [occupant_name], "rows": [{occupant_name: 54}]}
        assert '"Reused Goal"' in sql
        return {"columns": ["Reused Goal"], "rows": [{"Reused Goal": 73}]}

    monkeypatch.setattr(xmla_server, "execute_query", execute_ordinary)
    _, cells = await values(f"SELECT {{{ordinary}}} ON COLUMNS FROM [m]")
    assert [float(cell.text) for cell in cells] == [73]
    _, cells = await values(f"SELECT {{{occupant}}} ON COLUMNS FROM [m]")
    assert [float(cell.text) for cell in cells] == [54]
    response = await _execute_native_statement(f"SELECT {{[Measures].[{original_address}]}} ON 0 FROM [m]")
    assert b"ordinary measure is unavailable" in response.body

    _, cells = await values('SELECT FROM [m] WHERE (KPIStatus("other"))')
    assert [float(cell.text) for cell in cells] == [-1]

    assert capture == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("outer_member", "evaluation_fails"), [
    (None, False), ("EMEA", False), ("APAC", False), ("EMEA", True),
])
async def test_native_trend_uses_intersection_of_subselect_and_outer_slicer(
    monkeypatch, outer_member, evaluation_fails,
):
    row, = mdschema._rows_kpis("m", [_KPI_AA], _MEASURES)
    result = {"trend": None}
    if evaluation_fails:
        result.update(trend=1, status=1, status_label="On Track", evaluation_failed=True)
    batch = AsyncMock(return_value={_KPI_AA["id"]: result})
    outer = f'WHERE ([Region].[Region].[{outer_member}])' if outer_member else ""
    body, model_wide = await _run_execute(
        f'SELECT {{{row["KPI_TREND"]}}} ON COLUMNS FROM '
        '(SELECT {[Region].[Region].[EMEA], [Region].[Region].[LATAM]} ON COLUMNS FROM [m]) '
        + outer,
        {"trend": 1}, monkeypatch, batch=batch,
    )
    model_wide.assert_not_awaited()
    if outer_member != "APAC":
        batch.assert_awaited_once()
        expected_filter = (
            {"dimension_id": "d1", "operator": "eq", "value": "EMEA"}
            if outer_member else
            {"dimension_id": "d1", "operator": "in", "values": ["EMEA", "LATAM"]}
        )
        assert batch.call_args.kwargs["filters"] == [expected_filter]
        root = ET.fromstring(body)
        if evaluation_fails:
            assert root.findtext(".//{*}faultcode") == xmla_server.XMLA_SERVER_FAULT_CODE
            assert root.find(".//{*}CellData") is None
        else:
            cell, = root.findall(".//{*}CellData/{*}Cell/{*}Value")
            assert cell.get("{http://www.w3.org/2001/XMLSchema-instance}nil") == "true"
    else:
        batch.assert_not_awaited()
        assert "empty member intersection" in body


@pytest.mark.asyncio
async def test_native_trend_refuses_a_mixed_all_member_subselect(monkeypatch):
    row, = mdschema._rows_kpis("m", [_KPI_AA], _MEASURES)
    batch = AsyncMock()
    body, model_wide = await _run_execute(
        f'SELECT {{{row["KPI_TREND"]}}} ON COLUMNS FROM '
        '(SELECT {[Region].[Region].[All], [Region].[Region].[EMEA]} ON 0 FROM [m])',
        {"trend": 1}, monkeypatch, batch=batch,
    )
    assert "same hierarchy level" in body
    batch.assert_not_awaited()
    model_wide.assert_not_awaited()


@pytest.mark.asyncio
async def test_consts_only_status_query_bypasses_sql_expansion(monkeypatch):
    """Review R2 finding 3 guard: a consts-only status query (no real measure, no
    dimension) must NOT reach the SQL router — otherwise every measure was dropped
    and _mdx_to_sql would expand to ALL model measures (a full scan + a spurious
    LAST_NON_EMPTY fault on LNE models). The short-circuit builds a single cell."""
    capture: list[str] = []
    body, mock_eval = await _run_execute(
        "SELECT {[Measures].[__tessallite_kpi__kpi-aa_status]} ON COLUMNS FROM [m]",
        {"value": None, "status": 0},
        monkeypatch,
        capture=capture,
        rows=[{"fee_amount": 1.0}],  # would be returned IF the SQL path ran
    )
    assert "Fault" not in body, body
    mock_eval.assert_awaited_once()
    # The SQL router must not be consulted at all for a consts-only query.
    assert capture == [], capture
    assert ">0<" in body or ">0.0</Value>" in body, body


@pytest.mark.asyncio
@pytest.mark.parametrize("status_member", [
    "[Measures].[__tessallite_kpi__kpi-aa_status]",
    'KPIStatus("aa")',
])
async def test_execute_kpi_status_uses_each_regions_governed_verdict(monkeypatch, status_member):
    """Bug-14040: a PivotTable and a KPI call both show the verdict for each region."""
    verdicts = {"APAC": 1, "EMEA": 0, "LATAM": -1}

    async def evaluate(kpi_ids, *, filters, **scope):
        selected = next(filter_ for filter_ in filters if filter_["dimension_id"] == "d1")
        assert selected["operator"] == "eq"
        return {kpi_ids[0]: {"status": verdicts[selected["value"]]}}

    body, unfiltered = await _run_execute(
        f"SELECT {{{status_member}}} ON COLUMNS, "
        "{[Region].[Region].Members} ON ROWS FROM [m]",
        {"value": 1.0, "status": 1},
        monkeypatch,
        batch=AsyncMock(side_effect=evaluate),
    )
    root = ET.fromstring(body)
    assert root.find(".//{*}Fault") is None, body
    regions = root.findall(".//{*}Axis[@name='Axis1']//{*}Member/{*}Caption")
    assert [region.text for region in regions] == list(verdicts)
    cells = root.findall(".//{*}CellData/{*}Cell")
    assert {regions[int(cell.attrib["CellOrdinal"])].text: int(cell.findtext("{*}Value"))
            for cell in cells} == verdicts
    unfiltered.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("status_member", [
    "[Measures].[__tessallite_kpi__kpi-aa_status]",
    'KPIStatus("aa")',
])
async def test_region_status_distinguishes_all_and_null(monkeypatch, status_member):
    detail = {"APAC": (10, 1), "EMEA": (20, 0), "LATAM": (30, -1), None: (40, 1)}

    async def execute(model_id, sql, *args, **kwargs):
        if _selects_only(sql, "Region"):
            return _member_result("Region", detail)
        if '"Region"' in sql:
            return _query_result(["Region", "fee_amount"], [
                {"Region": region, "fee_amount": amount} for region, (amount, _) in detail.items()
            ])
        return _query_result(["fee_amount"], [{"fee_amount": 100}])

    async def evaluate(kpi_ids, *, filters, **scope):
        selected, = filters
        assert selected["dimension_id"] == "d1"
        if selected["operator"] == "is_null":
            region = None
        else:
            assert selected["operator"] == "eq" and selected["value"] is not None
            region = selected["value"]
        return {kpi_ids[0]: {"status": detail[region][1]}}

    body, population = await _run_execute(
        f"SELECT {{[Measures].[fee_amount], {status_member}}} ON COLUMNS, "
        "DrilldownLevel({[Region].[Region].[All]}) ON ROWS FROM [m]",
        {"value": 100, "status": -1}, monkeypatch,
        batch=AsyncMock(side_effect=evaluate), execute=execute,
    )
    root = ET.fromstring(body)
    assert root.find(".//{*}Fault") is None, body
    population.assert_awaited_once()
    columns = root.findall(".//{*}Axis[@name='Axis0']//{*}UName")
    assert [column.text for column in columns] == [
        "[Measures].[fee_amount]", "[Measures].[__tessallite_kpi__kpi-aa_status]",
    ]
    expected = {
        canonical_member_uname("[Dimensions].[Region]", "Region", [key], is_multi_level=False): values
        for key, values in detail.items()
    }
    expected["[Dimensions].[Region].[All]"] = (100, -1)
    members = root.findall(".//{*}Axis[@name='Axis1']//{*}Member/{*}UName")
    assert len(members) == len(expected)
    assert {member.text for member in members} == expected.keys()
    cells = root.findall(".//{*}CellData/{*}Cell")
    assert len(cells) == 2 * len(expected)
    assert {int(cell.attrib["CellOrdinal"]): float(cell.findtext("{*}Value")) for cell in cells} == {
        2 * i + j: value for i, member in enumerate(members)
        for j, value in enumerate(expected[member.text])
    }


@pytest.mark.asyncio
async def test_region_status_rejects_missing_detail_key(monkeypatch):
    batch = AsyncMock()
    body, population = await _run_execute(
        'SELECT {KPIStatus("aa")} ON COLUMNS, '
        'NON EMPTY DrilldownLevel({[Region].[Region].[All]}) ON ROWS FROM [m]',
        {"status": 1}, monkeypatch, batch=batch,
        execute=AsyncMock(return_value=_query_result(["Region"], [{"Region": "APAC"}, {}])),
    )
    assert "KPI axis coordinates are unavailable" in body
    assert ET.fromstring(body).find(".//{*}Fault") is not None
    batch.assert_not_awaited()
    population.assert_not_awaited()


@pytest.mark.asyncio
async def test_dimension_named_like_status_member_does_not_fault(monkeypatch):
    """Review finding 1 regression guard: a DIMENSION captioned 'aa Status' (next
    to a KPI 'aa') must NOT be mistaken for the synthetic status member. Detection
    matches the FULL unique name [Measures].[__tessallite_kpi__kpi-aa_status], which a dimension member
    reference never contains — so an innocent pivot over that dimension executes
    normally instead of hitting the dimension-breakdown fail-loud."""
    async def fri(catalog, tenant_slug, jwt_token):
        xmla_server._remember_model_slug("model-1", {"slug": "m"})
        return "model-1", "project-1", None, None

    async def fmm(model_id, tenant_slug, jwt_token, **kw):
        return list(_MEASURES)

    async def fmd(model_id, tenant_slug, jwt_token, **kw):
        return [{"id": "d1", "name": "aa Status"}]

    async def fmh(model_id, tenant_slug, jwt_token, **kw):
        return []

    async def fns(*a, **kw):
        return []

    async def fkpis(model_id, tenant_slug, jwt_token, **kw):
        return [dict(_KPI_AA)]

    async def feq(sql, model_id, tenant_slug, jwt_token, protocol="dax", **_kw):
        if _selects_only(sql, "aa Status"):
            return _member_result("aa Status", ("North", "South"))
        return _query_result(
            ["aa Status", "fee_amount"],
            [{"aa Status": "North", "fee_amount": 10.0}, {"aa Status": "South", "fee_amount": 20.0}],
        )

    mock_eval = AsyncMock(return_value={"value": 1.0, "status": 1})
    for name, fn in {"_resolve_model_id": fri, "get_model_measures": fmm,
                     "get_model_dimensions": fmd, "get_model_hierarchies": fmh,
                     "get_model_named_sets": fns, "get_model_kpis": fkpis,
                     "execute_query": feq}.items():
        monkeypatch.setattr(xmla_server, name, fn)
    monkeypatch.setattr(xmla_server, "evaluate_kpi_governed", mock_eval)

    stmt = ("SELECT {[Measures].[fee_amount]} ON COLUMNS, "
            "{[aa Status].[aa Status].Members} ON ROWS FROM [m]")
    execute_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body>
    <Execute xmlns="urn:schemas-microsoft-com:xml-analysis">
      <Command><Statement>{stmt}</Statement></Command>
      <Properties><PropertyList><Catalog>m</Catalog></PropertyList></Properties>
    </Execute>
  </soap:Body>
</soap:Envelope>"""
    root = ET.fromstring(execute_xml)
    method_el = xmla_server._find_method(root)
    resp = await xmla_server._handle_execute(
        method_el, tenant_slug="demo", jwt_token="tok", session_id="sid-f1",
    )
    body = resp.body.decode("utf-8") if isinstance(resp.body, bytes) else str(resp.body)
    assert "Fault" not in body, body
    assert "dimension breakdown" not in body, body
    # The KPI status governed authority must NOT be consulted for a plain
    # dimension pivot that never references the status member.
    mock_eval.assert_not_awaited()


@pytest.mark.asyncio
async def test_execute_status_member_with_where_slicer_fails_loud(monkeypatch):
    """Bug-8383: a WHERE dimension slicer reaches governed batch evaluation."""
    mock_batch = AsyncMock(return_value={_KPI_AA["id"]: {"status": 1}})
    body, mock_eval = await _run_execute(
        "SELECT {[Measures].[__tessallite_kpi__kpi-aa_status]} ON COLUMNS FROM [m] "
        "WHERE ([Region].[Region].[EMEA])",
        {"value": 1.0, "status": 1},
        monkeypatch,
        batch=mock_batch,
    )
    assert "Fault" not in body, body
    mock_eval.assert_not_awaited()
    mock_batch.assert_awaited_once()
    assert mock_batch.await_args.kwargs["filters"] == [{
        "dimension_id": "d1",
        "operator": "eq",
        "value": "EMEA",
    }]


@pytest.mark.asyncio
async def test_bug8383_bare_dimension_where_batches_or_faults(monkeypatch):
    """Bug-8383/L1-R1-004: a bare dimension slicer is never silently dropped."""
    mock_batch = AsyncMock(return_value={_KPI_AA["id"]: {"status": 1}})
    body, mock_eval = await _run_execute(
        "SELECT {[Measures].[__tessallite_kpi__kpi-aa_status]} ON COLUMNS FROM [m] "
        "WHERE [Region].[Region].[EMEA]",
        {"value": 1.0, "status": 1},
        monkeypatch,
        batch=mock_batch,
    )
    if "Fault" in body:
        # The structured admission parser may reject this legacy bare syntax;
        # that is still fail-closed and cannot reach an unsliced evaluation.
        assert "could not be parsed" in body, body
        mock_eval.assert_not_awaited()
        mock_batch.assert_not_awaited()
    else:
        mock_eval.assert_not_awaited()
        mock_batch.assert_awaited_once()
        assert mock_batch.await_args.kwargs["filters"] == [{
            "dimension_id": "d1",
            "operator": "eq",
            "value": "EMEA",
        }]


@pytest.mark.asyncio
async def test_dimension_named_like_goal_member_not_overwritten(monkeypatch):
    """Review finding 2 regression guard (pre-existing Bug-6888 goal seam, fixed in
    this lane): a DIMENSION captioned 'Net Revenue Goal' must NOT be matched by the
    goal-constant post-join, which would overwrite the dimension column on every row
    (silent wrong numbers). Detection now matches the full unique name
    [Measures].[Net Revenue Goal], which a dimension member reference never
    contains, so the dimension values survive."""
    goal_kpi = {
        "id": "k-nr", "name": "Net Revenue", "display_name": "Net Revenue",
        "expression": 'measure("fee_amount")', "value_measure_id": None,
        "target_type": "static", "target_value": 188914000.0,
        "status_expression": "", "parent_kpi_id": None,
    }

    async def fri(catalog, tenant_slug, jwt_token):
        xmla_server._remember_model_slug("model-1", {"slug": "m"})
        return "model-1", "project-1", None, None

    async def fmm(model_id, tenant_slug, jwt_token, **kw):
        return list(_MEASURES)

    async def fmd(model_id, tenant_slug, jwt_token, **kw):
        return [{"id": "d1", "name": "Net Revenue Goal"}]

    async def fmh(model_id, tenant_slug, jwt_token, **kw):
        return []

    async def fns(*a, **kw):
        return []

    async def fkpis(model_id, tenant_slug, jwt_token, **kw):
        return [dict(goal_kpi)]

    async def feq(sql, model_id, tenant_slug, jwt_token, protocol="dax", **_kw):
        if _selects_only(sql, "Net Revenue Goal"):
            return _member_result("Net Revenue Goal", ("North", "South"))
        return _query_result(
            ["Net Revenue Goal", "fee_amount"],
            [{"Net Revenue Goal": "North", "fee_amount": 10.0}, {"Net Revenue Goal": "South", "fee_amount": 20.0}],
        )

    for name, fn in {"_resolve_model_id": fri, "get_model_measures": fmm,
                     "get_model_dimensions": fmd, "get_model_hierarchies": fmh,
                     "get_model_named_sets": fns, "get_model_kpis": fkpis,
                     "execute_query": feq}.items():
        monkeypatch.setattr(xmla_server, name, fn)

    stmt = ("SELECT {[Measures].[fee_amount]} ON COLUMNS, "
            "{[Net Revenue Goal].[Net Revenue Goal].Members} ON ROWS FROM [m]")
    execute_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body>
    <Execute xmlns="urn:schemas-microsoft-com:xml-analysis">
      <Command><Statement>{stmt}</Statement></Command>
      <Properties><PropertyList><Catalog>m</Catalog></PropertyList></Properties>
    </Execute>
  </soap:Body>
</soap:Envelope>"""
    root = ET.fromstring(execute_xml)
    method_el = xmla_server._find_method(root)
    resp = await xmla_server._handle_execute(
        method_el, tenant_slug="demo", jwt_token="tok", session_id="sid-f2",
    )
    body = resp.body.decode("utf-8") if isinstance(resp.body, bytes) else str(resp.body)
    assert "Fault" not in body, body
    # The dimension members must NOT be overwritten by the goal constant.
    assert "North" in body and "South" in body, body
    # The static goal constant must NOT have hijacked the dimension column.
    assert "188914000" not in body, body


@pytest.mark.asyncio
async def test_hidden_backed_kpi_status_not_served_on_nontechnical_view(monkeypatch):
    """A withheld model-service proof cannot become a synthetic status.

    Execute keeps metadata for translation; model-service owns the proof for
    every consumption caller. The model-service published-lineage tests cover
    its denied bind, while this test covers the gateway's verdict consumer.
    """
    hidden_measures = [{"id": "m-fee", "name": "fee_amount",
                        "default_agg": "sum", "is_hidden": True}]

    async def fri(catalog, tenant_slug, jwt_token):
        xmla_server._remember_model_slug("model-1", {"slug": "m"})
        return "model-1", "project-1", None, None  # persona None -> non-technical

    async def fmm(model_id, tenant_slug, jwt_token, **kw):
        return list(hidden_measures)

    async def fmd(model_id, tenant_slug, jwt_token, **kw):
        return []

    async def fmh(model_id, tenant_slug, jwt_token, **kw):
        return []

    async def fns(*a, **kw):
        return []

    async def fkpis(model_id, tenant_slug, jwt_token, **kw):
        return []  # model-service withholds this KPI after its bind fails

    async def feq(sql, model_id, tenant_slug, jwt_token, protocol="dax", **_kw):
        return {"columns": [], "rows": []}

    mock_eval = AsyncMock(return_value={"value": 1.0, "status": 1})
    for name, fn in {"_resolve_model_id": fri, "get_model_measures": fmm,
                     "get_model_dimensions": fmd, "get_model_hierarchies": fmh,
                     "get_model_named_sets": fns, "get_model_kpis": fkpis,
                     "execute_query": feq}.items():
        monkeypatch.setattr(xmla_server, name, fn)
    monkeypatch.setattr(xmla_server, "evaluate_kpi_governed", mock_eval)
    async def bound_surface(*a, **kw):
        return {"measures": set(), "dimensions": set(), "hierarchies": set()}
    monkeypatch.setattr(xmla_server, "get_model_field_surface", bound_surface)

    stmt = "SELECT {[Measures].[__tessallite_kpi__kpi-aa_status]} ON COLUMNS FROM [m]"
    execute_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body>
    <Execute xmlns="urn:schemas-microsoft-com:xml-analysis">
      <Command><Statement>{stmt}</Statement></Command>
      <Properties><PropertyList><Catalog>m</Catalog></PropertyList></Properties>
    </Execute>
  </soap:Body>
</soap:Envelope>"""
    root = ET.fromstring(execute_xml)
    method_el = xmla_server._find_method(root)
    await xmla_server._handle_execute(
        method_el, tenant_slug="demo", jwt_token="tok", session_id="sid-f1h",
    )
    # The withheld KPI's governed status must never be consulted/served.
    mock_eval.assert_not_awaited()


# ---------------------------------------------------------------------------
# Wave C #3 — the structured MDX parser is the ADMISSION AUTHORITY.
#
# Contract: the Execute path FAILS CLOSED (SOAP client fault) when the structured
# MDX parser is UNAVAILABLE or reports a syntax/error node (has_error), for EVERY
# MDX statement class. The regex/SQL translator runs only after a clean structured
# parse — a malformed statement never reaches execution via a fallback
# interpretation. The Bug-8009 "fallback interpretation — verify the result"
# WARNING is removed. The MDX grammar was FIXED (Bug-9443) so has_error is a
# RELIABLE signal — comments, Filter/Left/CurrentMember, subselects, and
# Generate/Ascendants inside WITH MEMBER/SET now parse cleanly, so the gate does
# not refuse valid Excel/Power BI queries. DAX (EVALUATE/DEFINE) is exempt.
# ---------------------------------------------------------------------------

from src.dax.ts_mdx_parser import MDXParserUnavailableError  # noqa: E402


def test_admission_admits_clean_plain_select():
    parsed = xmla_server._parse_mdx_for_execute(
        "SELECT {[Measures].[amount]} ON COLUMNS FROM [modely]"
    )
    assert parsed.cube_name == "modely"
    assert not parsed.has_error


@pytest.mark.parametrize(
    "stmt",
    [
        # line/block comments (now a grammar `extra`)
        "// pivot refresh\nSELECT {[Measures].[amount]} ON COLUMNS FROM [modely]",
        "/* x */ SELECT {[Measures].[amount]} ON COLUMNS FROM [modely]",
        # Filter/Left/CurrentMember string predicate (operators in func args)
        'SELECT Filter([Geo].[Geo].Members, Left([Geo].[Geo].CurrentMember.Name, 2) '
        '= "US") ON ROWS, {[Measures].[Amount]} ON COLUMNS FROM [m]',
        # subselect FROM-clause with a paren-wrapped tuple axis
        "SELECT {[Measures].[base_amount]} ON COLUMNS FROM "
        "(SELECT ({[city_dim].[city_dim].&[Berlin]}) ON COLUMNS FROM [m])",
        # WITH MEMBER over a set + Generate/Ascendants + DIMENSION PROPERTIES
        "WITH MEMBER [Measures].[G] AS 'AGGREGATE({[a].[a].[A],[a].[a].[B]})'\n"
        "SET FS As '{[a].[a].[All]}'\n"
        "SELECT {[Measures].[G]} on ROWS, "
        "Hierarchize(Generate(FS, Ascendants([a].[a].currentmember))) "
        "DIMENSION PROPERTIES PARENT_UNIQUE_NAME ON COLUMNS FROM [m]",
        # trailing CELL PROPERTIES clause
        "SELECT {[Measures].[amount]} ON COLUMNS FROM [m] CELL PROPERTIES VALUE, FORMATTED_VALUE",
        # WC3-B1: valid WHERE slicers (KPI/STRTOSET/@param/nested-tuple/arithmetic)
        'SELECT FROM [modely] WHERE (KPIValue("Net Revenue"))',
        "SELECT {[Measures].[amount]} ON 0 FROM [m] WHERE (STRTOSET(@Region, CONSTRAINED))",
        "SELECT {[Measures].[amount]} ON 0 FROM [m] WHERE "
        "(([geo].[geo].&[US]), ([time].[time].&[2024]))",
        "SELECT {[Measures].[amount]} ON 0 FROM [m] WHERE ([Measures].[amount] * 2)",
    ],
)
def test_admission_admits_valid_mdx_after_grammar_fix(stmt):
    # These are valid SSAS MDX shapes the grammar previously over-flagged. After
    # the Wave C grammar fix they parse CLEANLY (has_error False) and are admitted.
    parsed = xmla_server._parse_mdx_for_execute(stmt)  # must not raise
    assert not parsed.has_error


def test_admission_admits_dax_behind_leading_comment():
    # WC3-U2: a DAX statement behind a leading line/block comment is still
    # recognised as DAX and admitted past the MDX has_error gate (does not raise).
    for stmt in (
        "// refresh\nEVALUATE SUMMARIZECOLUMNS([Region])",
        "/* c */ EVALUATE ROW(\"x\", 1)",
    ):
        parsed = xmla_server._parse_mdx_for_execute(stmt)  # must not raise
        assert parsed is not None


@pytest.mark.parametrize(
    "stmt",
    [
        "SELECT {[Measures].[amount]} ON COLUMNS FROM",        # no cube
        "SELECT {[Measures].[amount]} ON COLUMNS",             # no FROM
        "DROP TABLE users; SELECT 1",                           # not MDX
        "SELECT {[Measures].[amount]} ON 0 FROM [c] WHERE ((((",  # unbalanced
    ],
)
def test_admission_refuses_malformed_mdx(stmt):
    # Wave C #3: the has_error gate now REJECTS malformed MDX — it never reaches
    # the regex translator via a fallback interpretation.
    with pytest.raises(ValueError, match="could not be parsed"):
        xmla_server._parse_mdx_for_execute(stmt)


def test_admission_admits_dax_evaluate():
    # DAX is not MDX; the MDX grammar cannot parse it (has_error), but DAX is
    # EXEMPT from the has_error gate — the DAX translator is its authority.
    parsed = xmla_server._parse_mdx_for_execute(
        'EVALUATE SUMMARIZECOLUMNS([Region], "amt", SUM(Fact[base_amount]))'
    )
    assert parsed is not None


@pytest.mark.asyncio
async def test_execute_refuses_malformed_mdx_before_dispatch(monkeypatch):
    """End-to-end: a malformed MDX Execute faults as a SOAP client error and the
    query is NEVER dispatched — the has_error gate rejects it at admission."""
    fakes = _make_fakes({"value": 1.0, "status": 1})
    for name, fn in fakes.items():
        monkeypatch.setattr(xmla_server, name, fn)
    not_called = AsyncMock(side_effect=AssertionError("execute_query was reached"))
    monkeypatch.setattr(xmla_server, "execute_query", not_called)

    stmt = "SELECT {[Measures].[fee_amount]} ON COLUMNS FROM"  # malformed: no cube
    execute_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body>
    <Execute xmlns="urn:schemas-microsoft-com:xml-analysis">
      <Command><Statement>{stmt}</Statement></Command>
      <Properties><PropertyList><Catalog>m</Catalog></PropertyList></Properties>
    </Execute>
  </soap:Body>
</soap:Envelope>"""
    root = ET.fromstring(execute_xml)
    method_el = xmla_server._find_method(root)
    resp = await xmla_server._handle_execute(
        method_el, tenant_slug="demo", jwt_token="tok", session_id="sid-mal",
    )
    body = resp.body.decode("utf-8") if isinstance(resp.body, bytes) else str(resp.body)
    assert "Fault" in body, body
    assert "could not be parsed" in body, body
    not_called.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(("region", "expected"), [("EMEA", 42.5), ("LATAM", 18.0)])
async def test_execute_returns_kpi_value_for_the_where_slicer(monkeypatch, region, expected):
    async def evaluate_batch(kpi_ids, *, filters, **_scope):
        cells = {"EMEA": 42.5, "LATAM": 18.0}
        selection, = filters
        assert selection["dimension_id"] == "d1"
        assert selection["operator"] == "eq"
        return {kpi_id: {"value": cells[selection["value"]]} for kpi_id in kpi_ids}

    capture = []
    body, model_wide = await _run_execute(
        f'SELECT FROM [m] WHERE (KPIValue("aa"), [Region].[Region].[{region}])',
        {"value": 99.0}, monkeypatch, capture=capture, batch=evaluate_batch,
    )
    cell, = ET.fromstring(body).findall(".//{*}CellData/{*}Cell/{*}Value")
    assert float(cell.text) == expected, body
    assert capture and all(_selects_only(sql, "Region") for sql in capture)
    model_wide.assert_not_awaited()


def _viewer_kpi(kpi, **properties):
    return {
        key: value for key, value in {
            **kpi, "native_metadata": native_kpi_metadata(kpi, **properties).model_dump(),
        }.items() if key not in {
            "expression", "target_expression", "target_measure_id", "business_definition", "status_expression",
        }
    }


@pytest.mark.parametrize(("quote", "sliced", "name"), [
    ('"', False, "Amount"),
    ('"', False, '[Measures].[Not a reference] "nette" d\'été'),
    ("'", True, '[Measures].[Not a reference] "nette" d\'été'),
])
@pytest.mark.parametrize(("function", "value_type"), [("KPIValue", "long"), ("KPIGoal", "decimal")])
async def test_execute_keeps_exact_kpi_properties(monkeypatch, quote, sliced, name, function, value_type):
    """Bug-15712 and Bug-15713: governed values and goals reach XMLA exactly."""
    literal = quote + name.replace(quote, quote * 2) + quote
    kpi = _viewer_kpi(
        dict(_KPI_AA, name=name, target_type="measure", target_measure_id="m-target"),
        value_data_type="bigint", goal_data_type="currency",
    )
    measures = [
        dict(_MEASURES[0], source_column_data_type="bigint"),
        {"id": "m-target", "name": "budget", "source_column_data_type": "money"},
    ]
    exact_value = "9007199254740993"
    exact_target = "900719925474099.1234"
    evaluated = {"value": 9007199254740992.0, "value_str": exact_value, "target": exact_target}
    slicer = ", [Region].[Region].[EMEA]" if sliced else ""
    capture = []
    body, unfiltered = await _run_execute(
        f"SELECT FROM [m] WHERE ({function}({literal}){slicer})",
        evaluated, monkeypatch, proved_kpis=[kpi], raw_measures=measures, capture=capture,
    )
    ns_type = "{http://www.w3.org/2001/XMLSchema-instance}type"
    cells = ET.fromstring(body).findall(".//{*}CellData/{*}Cell/{*}Value")
    expected = exact_value if function == "KPIValue" else exact_target
    assert [(cell.attrib[ns_type], cell.text) for cell in cells] == [(f"xsd:{value_type}", expected)], body
    assert bool(capture) == sliced
    assert all(_selects_only(sql, "Region") for sql in capture)
    assert unfiltered.await_count == (0 if sliced else 1)


@pytest.mark.parametrize("name", ["O'Brien", "O''Brien"])
async def test_quoted_calculation_resolves_the_exact_published_kpi(monkeypatch, name):
    """Bug-15713 and Bug-16819: each spelling selects its own governed KPI."""
    kpis = [
        _viewer_kpi(dict(_KPI_AA, id="one-apostrophe", name="O'Brien"), value_data_type="bigint"),
        _viewer_kpi(dict(_KPI_AA, id="two-apostrophes", name="O''Brien"), value_data_type="bigint"),
    ]
    values = {"one-apostrophe": "9007199254740993", "two-apostrophes": "9007199254740995"}
    measures = [dict(_MEASURES[0], source_column_data_type="bigint")]
    expression = f'KPIValue("{name}")'
    quoted = expression.replace("'", "''")

    async def evaluate(kpi_ids, *, filters, **_scope):
        assert filters == [{"dimension_id": "d1", "operator": "eq", "value": "EMEA"}]
        return {kpi_id: {"value_str": values[kpi_id]} for kpi_id in kpi_ids}

    body, unfiltered = await _run_execute(
        f"WITH MEMBER [Measures].[Résultat] AS '{quoted}' "
        "SELECT {[Measures].[Résultat]} ON COLUMNS FROM [m] WHERE ([Region].[Region].[EMEA])",
        {}, monkeypatch, proved_kpis=kpis, raw_measures=measures, batch=evaluate,
    )
    cells = ET.fromstring(body).findall(".//{*}CellData/{*}Cell/{*}Value")
    expected = next(values[kpi["id"]] for kpi in kpis if kpi["name"] == name)
    assert [cell.text for cell in cells] == [expected], body
    unfiltered.assert_not_awaited()


@pytest.mark.parametrize(("target", "expression", "native_type", "guided", "type_code", "wire_type", "value"), [
    ("prior_period", None, "bigint", False, "20", "long", "9007199254740993"),
    ("prior_period", 'prior_period(measure("fee_amount"), "month")', "money", True,
     "6", "decimal", "900719925474099.1234"),
    ("expression", 'period_to_date(measure("fee_amount"), "year")', "bigint", False,
     "20", "long", "9007199254740993"),
    ("expression", 'pct_change(measure("fee_amount"), "month")', "money", False, "5", "double", "0.125"),
    ("expression", 'measure("fee_amount")', "bigint", False, "20", "long", "9007199254740993"),
    ("measure", 'measure("fee_amount") / 2', "bigint", True, "5", "double", "12.5"),
    ("measure", None, "bigint", True, "20", "long", "9007199254740993"),
    ("measure", None, "money", True, "6", "decimal", "900719925474099.1234"),
])
async def test_discovered_kpi_goal_keeps_the_type_of_its_definition(
    monkeypatch, target, expression, native_type, guided, type_code, wire_type, value,
):
    """Bug-15712: a goal carries the type of what the evaluator actually reads."""
    kpi = dict(_KPI_AA, expression='measure("fee_amount")', target_type=target,
               target_expression=expression, target_measure_id="m-fee")
    if guided:
        kpi["business_definition"] = {"_compiled": {
            "expression": kpi["expression"], "filter_predicates": ['"Region" = \'EMEA\''],
        }}
    kpi = _viewer_kpi(kpi, goal_data_type={"long": "bigint", "decimal": "currency", "double": "number"}[wire_type])
    measures = [dict(_MEASURES[0], source_column_data_type=native_type)]
    catalogue = mdschema.kpi_support_catalogue([kpi], measures, measures)
    goal = catalogue[(kpi["id"], "goal")]
    declared = mdschema.kpi_support_measures([kpi], {goal: (kpi["id"], "goal")}, measures)
    assert mdschema._rows_measures("m", declared)[0]["DATA_TYPE"] == type_code
    body, _ = await _run_execute(
        f"SELECT {{[Measures].[{goal}]}} ON 0 FROM [m]",
        {"target": value}, monkeypatch, proved_kpis=[kpi], raw_measures=measures,
    )
    assert f'<Value xsi:type="xsd:{wire_type}">{value}</Value>' in body


@pytest.mark.parametrize(("guided", "operation", "aggregation", "native_type", "code", "wire", "value"), [
    (True, "prior_period", None, "money", "6", "decimal", "900719925474099.1234"),
    (True, "prior_period", "avg", "money", "5", "double", "12.5"),
    (True, "fiscal_period_to_date", None, "money", "6", "decimal", "900719925474099.1234"),
    (True, "lag", None, "bigint", "20", "long", "9007199254740993"),
    (True, "moving_avg", None, "money", "5", "double", "12.5"),
    (True, "pct_change", None, "money", "5", "double", "0.125"),
    (False, "prior_period", None, "money", "6", "decimal", "900719925474099.1234"),
])
async def test_published_kpi_period_value_uses_its_effective_numeric_type(
    monkeypatch, guided, operation, aggregation, native_type, code, wire, value,
):
    operand = 'measure("fee_amount")'
    if aggregation:
        operand = f"{aggregation}({operand})"
    window = ', literal(3)' if operation in {"lag", "moving_avg"} else ""
    expression = f'{operation}({operand}, "month"{window})'
    kpi = dict(_KPI_AA, expression=expression)
    if guided:
        kpi["business_definition"] = {"_compiled": {
            "expression": expression,
            "base_expression": operand,
            "ti_type": "growth_pct" if operation == "pct_change" else operation,
        }}
        if aggregation:
            # The override and the guided formula can refer to the same measure
            # but execute different aggregations.
            kpi["business_definition"]["_compiled"].update(
                expression='prior_period(measure("fee_amount"), "month")',
                base_expression='measure("fee_amount")',
            )
    kpi = _viewer_kpi(
        kpi, period_value=True,
        value_data_type={"long": "bigint", "decimal": "currency", "double": "number"}[wire],
    )
    measures = [dict(_MEASURES[0], source_column_data_type=native_type)]
    exact = {"value": float(value), "value_str": value}
    fakes = _make_fakes(exact)
    fakes.update(
        get_model_measures=AsyncMock(return_value=measures),
        get_model_kpis=AsyncMock(return_value=[kpi]),
        list_all_models_for_tenant=AsyncMock(return_value=[]),
    )
    for name, func in fakes.items():
        monkeypatch.setattr(xmla_server, name, func)
    row, = await _discover_kpi_rows("MDSCHEMA_KPIS")
    member = row["KPI_VALUE"]
    catalogue = await _discover_kpi_rows("MDSCHEMA_MEASURES")
    assert next(row["DATA_TYPE"] for row in catalogue if row["MEASURE_UNIQUE_NAME"] == member) == code

    selections = (
        f"SELECT {{{member}}} ON 0 FROM [m]",
        'SELECT FROM [m] WHERE (KPIValue("aa"), [Region].[Region].[EMEA])',
    )
    for sliced, statement in enumerate(selections):
        captured_sql = []
        batch = AsyncMock(return_value={kpi["id"]: exact})
        body, unfiltered = await _run_execute(
            statement, exact, monkeypatch, capture=captured_sql, batch=batch,
            proved_kpis=[kpi], raw_measures=measures,
        )
        assert f'<Value xsi:type="xsd:{wire}">{value}</Value>' in body
        assert bool(captured_sql) == bool(sliced)
        assert all(_selects_only(sql, "Region") for sql in captured_sql)
        if sliced:
            unfiltered.assert_not_awaited()
            assert batch.call_args.kwargs["filters"] == [{"dimension_id": "d1", "operator": "eq", "value": "EMEA"}]
        else:
            batch.assert_not_awaited()
            unfiltered.assert_awaited_once()


def test_admission_fails_closed_when_parser_unavailable(monkeypatch):
    def _unavailable(_statement):
        raise MDXParserUnavailableError("no grammar")

    monkeypatch.setattr(xmla_server, "parse_mdx_statement", _unavailable)
    with pytest.raises(ValueError, match="structured MDX parser"):
        xmla_server._parse_mdx_for_execute(
            "SELECT {[Measures].[amount]} ON COLUMNS FROM [m]"
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["parse_session_cube_drop", "parse_mdx_statement"])
async def test_execute_fails_closed_when_parser_unavailable(monkeypatch, entry):
    """Execute reports parser unavailability without dispatching the query."""
    fakes = _make_fakes({"value": 1.0, "status": 1})
    for name, fn in fakes.items():
        monkeypatch.setattr(xmla_server, name, fn)
    not_called = AsyncMock(side_effect=AssertionError("execute_query was reached"))
    monkeypatch.setattr(xmla_server, "execute_query", not_called)

    def _unavailable(_statement):
        raise MDXParserUnavailableError("no grammar")

    monkeypatch.setattr(xmla_server, entry, _unavailable)

    stmt = "SELECT {[Measures].[fee_amount]} ON COLUMNS FROM [m]"
    execute_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body>
    <Execute xmlns="urn:schemas-microsoft-com:xml-analysis">
      <Command><Statement>{stmt}</Statement></Command>
      <Properties><PropertyList><Catalog>m</Catalog></PropertyList></Properties>
    </Execute>
  </soap:Body>
</soap:Envelope>"""
    root = ET.fromstring(execute_xml)
    method_el = xmla_server._find_method(root)
    resp = await xmla_server._handle_execute(
        method_el, tenant_slug="demo", jwt_token="tok", session_id="sid-8009",
    )
    body = resp.body.decode("utf-8") if isinstance(resp.body, bytes) else str(resp.body)
    assert "Fault" in body, body
    assert "structured MDX parser" in body, body
    not_called.assert_not_awaited()


@pytest.mark.parametrize(("status_formula", "status_value"), [("-1", "-1"), ("1 + 0", None)])
async def test_viewer_status_preserves_value_and_goal(monkeypatch, status_formula, status_value):
    kpi = _viewer_kpi(
        dict(_KPI_AA, status_expression=status_formula, expression='measure("fee_amount")',
             calc_agg_mode="aggregate_first", target_type="expression",
             target_expression='measure("target")'),
        value_data_type="bigint", goal_data_type="currency",
    )
    row, = mdschema._rows_kpis("m", [kpi], _MEASURES)
    value, goal, status = (row["KPI_" + prop] for prop in ("VALUE", "GOAL", "STATUS"))
    governed = {"value_str": "9007199254740993", "target": "900719925474099.1234", "status": 1}
    body, evaluator = await _run_execute(
        f"SELECT {{{value}, {goal}, {status}}} ON 0 FROM [m]",
        governed, monkeypatch, rows=[], proved_kpis=[kpi],
    )
    evaluator.assert_awaited_once()
    root = ET.fromstring(body)
    assert root.find(".//{*}Fault") is None, body
    values = root.findall(".//{*}CellData/{*}Cell/{*}Value")
    assert [value.text for value in values[:2]] == ["9007199254740993", "900719925474099.1234"]
    body, evaluator = await _run_execute(
        'SELECT FROM [m] WHERE (KPIStatus("aa"))', governed, monkeypatch, proved_kpis=[kpi],
    )
    evaluator.assert_not_awaited()
    function_value = ET.fromstring(body).find(".//{*}CellData/{*}Cell/{*}Value")
    assert function_value is not None, body
    for status in (values[2], function_value):
        if status_value is None:
            assert "select a KPI with a supported status" in status.findtext(".//{*}Description")
        else:
            assert status.text == status_value
