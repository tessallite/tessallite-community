"""A custom group crossed with another field lists only the group (Bug-10890).

"""
import re

import pytest
from defusedxml import ElementTree as ET

from src.dax import xmla_server

STATEMENT = (
    "WITH MEMBER [account_type].[account_type].[Both] AS "
    "Aggregate({[account_type].[account_type].&[CREDIT], [account_type].[account_type].&[DEBIT]}) "
    "SELECT {[Measures].[Amount]} ON COLUMNS, "
    "[year].[year].Members * {[account_type].[account_type].[Both]} ON ROWS FROM [m]"
)


@pytest.mark.asyncio
async def test_crossed_group_lists_only_the_group(monkeypatch):
    async def fake_resolve_model_id(catalog, tenant_slug, jwt_token):
        return "model-1", "project-1", None, None

    async def fake_measures(*a, **kw):
        return [{"id": "m1", "name": "Amount", "default_agg": "sum"}]

    async def fake_dims(*a, **kw):
        return [{"id": "d1", "name": "year", "source_column_id": "c1"},
                {"id": "d2", "name": "account_type", "source_column_id": "c2"}]

    async def fake_empty(*a, **kw):
        return []

    async def fake_execute_query(sql, model_id, tenant_slug, jwt_token, protocol="dax", **_kw):
        return {
            "columns": ["year", "account_type", "Amount"],
            "rows": [
                {"year": 2025, "account_type": "CREDIT", "Amount": 10},
                {"year": 2025, "account_type": "DEBIT", "Amount": 20},
                {"year": 2026, "account_type": "CREDIT", "Amount": 30},
                {"year": 2026, "account_type": "DEBIT", "Amount": 40},
            ],
            # The router reports a complete answer from one deployment, which
            # the governed member lookup for the group's name requires.
            "truncated": False,
            "executed_deployed_version_id": "v1",
            "executed_deploy_epoch": 1,
        }

    monkeypatch.setattr(xmla_server, "_resolve_model_id", fake_resolve_model_id)
    monkeypatch.setattr(xmla_server, "_resolve_model_slug", lambda *a, **k: _async("m"))
    monkeypatch.setattr(xmla_server, "get_model_measures", fake_measures)
    monkeypatch.setattr(xmla_server, "get_model_dimensions", fake_dims)
    monkeypatch.setattr(xmla_server, "get_model_hierarchies", fake_empty)
    monkeypatch.setattr(xmla_server, "get_model_named_sets", fake_empty)
    monkeypatch.setattr(xmla_server, "execute_query", fake_execute_query)
    envelope = (
        '<?xml version="1.0" encoding="UTF-8"?><soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">'
        '<soap:Body><Execute xmlns="urn:schemas-microsoft-com:xml-analysis"><Command><Statement>'
        + STATEMENT.replace("&", "&amp;")
        + '</Statement></Command><Properties><PropertyList><Catalog>m</Catalog></PropertyList></Properties>'
        '</Execute></soap:Body></soap:Envelope>'
    )
    method_el = xmla_server._find_method(ET.fromstring(envelope))
    resp = await xmla_server._handle_execute(method_el, tenant_slug="demo", jwt_token="tok", session_id="")
    body = resp.body.decode("utf-8", "replace")
    fault = re.search(r"<faultstring>(.*?)</faultstring>", body, re.S)
    assert fault is None, fault.group(1)
    axis = re.search(r'<Axis name="Axis1">(.*?)</Axis>', body, re.S)
    tuples = re.findall(r"<Tuple>(.*?)</Tuple>", axis.group(1), re.S) if axis else []
    captions = [re.findall(r"<Caption>(.*?)</Caption>", t) for t in tuples]
    # CrossJoin preserves the written factor order: year, then custom group.
    assert captions == [["2025", "Both"], ["2026", "Both"]]


async def _async(value):
    return value
