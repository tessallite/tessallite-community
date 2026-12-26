"""Bug-10554: responses the ADOMD.NET client in Power BI accepts.

Found on the live stack with Power BI Desktop's own ADOMD.NET client: it
refused every response ("The server sent an unrecognizable response") because
``<return>`` was in no namespace; Excel's MSOLAP provider accepts that.
Analysis Services writes the response element with the XMLA namespace as its
default. The client also reads the server version from ``DBMSVersion`` and
the server's kinds from ``ProviderType`` (multidimensional and tabular).

Guard: this module, and the live ADOMD.NET run in
work/issue-group-28-evidence/p5-live/. Tier: T2.
"""
from __future__ import annotations

import xml.etree.ElementTree as ET
import sqlite3

import pytest
import sqlglot

from src.dax import xmla_server
from src.dax.mdschema import _rows_datasources, _rows_properties, _build_rowset_xml
from src.router_client import QueryRouterError

pytestmark = pytest.mark.unit
_XMLA = "{urn:schemas-microsoft-com:xml-analysis}"
_ROWSET = "{urn:schemas-microsoft-com:xml-analysis:rowset}"


@pytest.mark.parametrize("element", ["DiscoverResponse", "ExecuteResponse"])
def test_return_is_an_xmla_element(element):
    body = xmla_server._soap_response(f"<tns:{element}><return><root/></return></tns:{element}>").body
    root = ET.fromstring(body)
    response = root.find(f".//{_XMLA}{element}")
    assert response is not None
    assert response.find(f"{_XMLA}return") is not None


def test_the_server_version_is_reported():
    names = {row["PropertyName"]: row["Value"] for row in _rows_properties({})}
    assert names["DBMSVersion"] == names["ProviderVersion"]


def test_discovery_without_host_uses_public_endpoint_or_explicit_override(monkeypatch):
    from shared.config import bootstrap
    from shared.config.settings import get_settings

    monkeypatch.setattr(bootstrap, "_SNAPSHOT", {})
    monkeypatch.setattr(get_settings(), "GATEWAY_XMLA_PUBLIC_URL", "https://public.example/")
    assert _rows_datasources("")[0]["URL"] == "https://public.example/api/v1/xmla/"
    override = "https://proxy.example/xmla/"
    monkeypatch.setitem(bootstrap._SNAPSHOT, "xmla.datasource_url_fallback", override)
    assert _rows_datasources("")[0]["URL"] == override
    assert _rows_datasources("https://host.example/")[0]["URL"] == "https://host.example/"


def test_the_data_source_lists_each_provider_type():
    columns = [{"name": "DataSourceName", "required": True},
               {"name": "ProviderType", "required": True, "maxOccurs": "unbounded"}]
    xml = _build_rowset_xml(columns, _rows_datasources("https://gw/xmla/"))
    row = ET.fromstring(xml).find(f".//{_ROWSET}row")
    assert [e.text for e in row.findall(f"{_ROWSET}ProviderType")] == ["MDP", "TDP"]


@pytest.mark.asyncio
@pytest.mark.parametrize("aggregation,cause,status,ordinary", [
    ("SUM", "no_comparison_level", 422, True),
    ("COUNT", "no_comparison_level", 422, True),
    ("SUM", "no_comparison_level", 422, False),
    ("SUM", "no_period_on_report", 422, True),
    ("SUM", "several_periods_per_row", 422, True),
    ("SUM", "no_comparison_level", 403, True),
])
async def test_dax_maps_only_authoritative_above_grain_values_to_blank(
    monkeypatch, aggregation, cause, status, ordinary,
):
    """Bug-12982: keep ordinary values; an undefined COUNT is blank, not zero.

    The governed service owns the grain/security decision. Exercise the real
    DAX planner and SOAP response around that typed remote outcome.
    """
    async def models(*args, **kwargs):
        return [{"id": "model-1", "display_name": "Sales"}]

    monkeypatch.setattr(xmla_server, "list_all_models_for_tenant", models)
    db = sqlite3.connect(":memory:")
    db.execute('CREATE TABLE demo ("Year" INTEGER, "Amount" REAL, "Prior" REAL)')
    db.executemany("INSERT INTO demo VALUES (?, ?, ?)", [(2024, 30, 10), (2025, 70, 20)])
    calls = []

    async def execute(**kwargs):
        assert kwargs["model_id"] == "model-1"
        assert kwargs["persona_id"] == "persona-1"
        assert kwargs["include_hidden"] is False
        tree = sqlglot.parse_one(kwargs["sql"], read="postgres")
        calls.append(tree)
        references = {c.name for c in tree.find_all(sqlglot.exp.Column)}
        if "Prior" in references:
            raise QueryRouterError(
                "Source decision", status, error_type="measure_undefined_at_grain",
                measures=("Prior",), cause=cause,
            )
        if "Current" in references:
            # The actual router rejects row expressions that still read a
            # period measure; a NULL constant chooses that path. Its next
            # simple grouped query instead returns the typed grain outcome.
            if any(p.find(sqlglot.exp.Null) for p in tree.expressions):
                raise QueryRouterError("A period measure has no row-level value", 400)
            raise QueryRouterError(
                "Source decision", status, error_type="measure_undefined_at_grain",
                measures=("Current",), cause=cause,
            )
        cursor = db.execute(tree.sql(dialect="sqlite"))
        return {"rows": [dict(zip([c[0] for c in cursor.description], row))
                         for row in cursor.fetchall()]}

    try:
        response = await xmla_server._dax_answer(
            ('EVALUATE SUMMARIZECOLUMNS(Sales[Year], "Amount", [Amount], '
             f'"Prior", {aggregation}(Sales[Prior]), "Current", [Current])') if ordinary else
            'EVALUATE ROW("Prior", [Prior])',
            execute_query_fn=execute, model_id="model-1", tenant_slug="tenant",
            jwt_token="test-token", persona_id="persona-1", include_hidden=False,
            measures_meta=[
                {"id": "amount", "name": "Amount", "default_agg": "sum"},
                {"id": "prior", "name": "Prior", "default_agg": "sum",
                 "variant_kind": "prior_week", "variant_of_measure_id": "amount"},
                {"id": "current", "name": "Current", "default_agg": "sum",
                 "variant_kind": "wtd", "variant_of_measure_id": "amount"},
            ],
            dimensions_meta=[{"id": "year", "name": "Year", "data_type": "integer",
                              "source_column_id": "year-column"}],
            hierarchy_defs=[], model_slug="demo", session_id="session",
        )
    finally:
        db.close()
    root = ET.fromstring(response.body)
    if cause != "no_comparison_level" or status != 422:
        assert root.find(".//{http://schemas.xmlsoap.org/soap/envelope/}Fault") is not None
        assert "Source decision" in response.body.decode()
        assert len(calls) == 1
        return
    assert "Fault" not in response.body.decode(), response.body.decode()
    rows = root.findall(f".//{_ROWSET}row")
    if not ordinary:
        assert len(rows) == 1 and all(child.text is None for child in rows[0])
        assert len(calls) == 1
        return
    # The field order is Year, ordinary Amount, affected Prior. Empty cells
    # may be omitted or explicitly xsi:nil in an XMLA tabular rowset.
    assert len(rows) == 2
    values = [[child.text for child in row] for row in rows]
    assert [(int(v[0]), float(v[1])) for v in values] == [(2024, 30), (2025, 70)]
    assert all(all(cell is None for cell in v[2:]) for v in values)
    assert len(calls) == 3
