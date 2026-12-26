"""Bug-10928: a warning travels INSIDE the result root, in the exception namespace.

Real Excel rejected every drill-through that carried a notice: "The Messages
element ... (namespace ) cannot appear under Envelope/Body/ExecuteResponse."
The block was written after ``return`` with no namespace. MS-SSAS 2.2.4.1.2
(rowset) and 2.2.4.1.1 (mddataset) end the result ``root`` with an optional
``Messages`` element of type xmla-x:Messages (2.2.4.1.5.2), whose namespace is
``urn:schemas-microsoft-com:xml-analysis:exception`` and whose ``Warning``
children carry their text in attributes.

These tests parse the full SOAP response and assert element position and
namespace, for both emitters: drill-through and the capped member list.

Test escape: earlier tests asserted the block's text was present; no test
parsed the response the way a client does. Guard: this module. Tier: T2.
"""
from __future__ import annotations

import pytest
from defusedxml import ElementTree as ET

from src.dax import xmla_server
from src.dax.drillthrough_handler import DrillthroughResult, build_drillthrough_rowset

_SOAP = "http://schemas.xmlsoap.org/soap/envelope/"
_XMLA = "urn:schemas-microsoft-com:xml-analysis"
_ROWSET = "urn:schemas-microsoft-com:xml-analysis:rowset"
_EXC = "urn:schemas-microsoft-com:xml-analysis:exception"
_XSD = "http://www.w3.org/2001/XMLSchema"


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _result_parts(body: str, response_name: str):
    """(response element, return element, root element) of a parsed envelope."""
    envelope = ET.fromstring(body)
    response = envelope.find(f"{{{_SOAP}}}Body/{{{_XMLA}}}{response_name}")
    assert response is not None, body[:400]
    children = list(response)
    returns = [c for c in children if _local(c.tag) == "return"]
    assert len(returns) == 1
    roots = list(returns[0])
    assert [c.tag for c in roots] == [f"{{{_ROWSET}}}root"]
    return response, returns[0], roots[0]


def _assert_messages_last_in_root(response, root, expected_descriptions):
    # Nothing but <return> sits under the response element.
    assert [_local(c.tag) for c in response] == ["return"]
    # No Messages element exists anywhere in any other namespace or place.
    all_messages = [e for e in response.iter() if _local(e.tag) == "Messages"]
    assert len(all_messages) == 1
    root_children = list(root)
    messages = root_children[-1]
    assert messages is all_messages[0]
    assert messages.tag == f"{{{_EXC}}}Messages"
    # Schema first, then rows, then Messages: the rowset sequence order.
    assert root_children[0].tag == f"{{{_XSD}}}schema"
    assert all(c.tag == f"{{{_ROWSET}}}row" for c in root_children[1:-1])
    warnings = list(messages)
    assert [w.tag for w in warnings] == [f"{{{_EXC}}}Warning"] * len(expected_descriptions)
    assert [w.attrib["Description"] for w in warnings] == expected_descriptions
    for warning in warnings:
        assert set(warning.attrib) == {"WarningCode", "Description", "Source", "HelpFile"}
        assert int(warning.attrib["WarningCode"]) >= 0
        assert warning.attrib["Source"] == "Tessallite XMLA Gateway"
        assert list(warning) == []
        assert (warning.text or "") == ""


# ---------------------------------------------------------------------------
# Drill-through
# ---------------------------------------------------------------------------

async def _drill(monkeypatch, warnings, extra_properties=""):
    async def resolve(*_a, **_k):
        xmla_server._remember_model_slug("model-1", {"slug": "modely"})
        return "model-1", "project-1", None, None

    async def measures(*_a, **_k):
        return [{"id": "m1", "name": "base_amount", "default_agg": "sum"}]

    async def dimensions(*_a, **_k):
        return [{"id": "d1", "name": "country"}]

    async def empty(*_a, **_k):
        return []

    async def fake_drill(**_kwargs):
        xml = build_drillthrough_rowset(
            ["country", "base_amount"],
            [{"country": "A & B", "base_amount": 1}, {"country": "C", "base_amount": 2}],
        )
        return DrillthroughResult(xml, list(warnings), "next-token")

    for name, fn in {
        "_resolve_model_id": resolve, "get_model_measures": measures,
        "get_model_dimensions": dimensions, "get_model_hierarchies": empty,
        "get_model_kpis": empty, "handle_drillthrough": fake_drill,
    }.items():
        monkeypatch.setattr(xmla_server, name, fn)

    statement = (
        "DRILLTHROUGH MAXROWS 1000 SELECT FROM [modely] "
        "WHERE ([Measures].[base_amount])"
    )
    envelope = ET.fromstring(
        f'''<soap:Envelope xmlns:soap="{_SOAP}"><soap:Body>
        <Execute xmlns="{_XMLA}">
          <Command><Statement>{statement}</Statement></Command>
          <Properties><PropertyList><Catalog>modely</Catalog>{extra_properties}
          </PropertyList></Properties>
        </Execute></soap:Body></soap:Envelope>'''
    )
    response = await xmla_server._handle_execute(
        xmla_server._find_method(envelope), tenant_slug="acme-demo",
        jwt_token="token", session_id="sid-10928",
    )
    assert response.status_code == 200
    return response.body.decode("utf-8")


@pytest.mark.asyncio
async def test_drillthrough_warning_is_the_last_child_of_the_rowset_root(monkeypatch):
    first = 'Only the first 1,000 rows are shown; more "rows" exist <here>.'
    second = "Drill-through hierarchy resolution failed."
    body = await _drill(monkeypatch, [first, second])

    response, _return, root = _result_parts(body, "ExecuteResponse")
    _assert_messages_last_in_root(response, root, [first, second])
    rows = [c for c in root if c.tag == f"{{{_ROWSET}}}row"]
    assert [r.find(f"{{{_ROWSET}}}country").text for r in rows] == ["A & B", "C"]


@pytest.mark.asyncio
async def test_drillthrough_without_warnings_carries_no_messages_element(monkeypatch):
    body = await _drill(monkeypatch, [])

    response, _return, root = _result_parts(body, "ExecuteResponse")
    assert [_local(c.tag) for c in response] == ["return"]
    assert [e for e in response.iter() if _local(e.tag) == "Messages"] == []
    assert [_local(c.tag) for c in root] == ["schema", "row", "row"]


@pytest.mark.asyncio
async def test_opt_in_cursor_stays_beside_return_and_messages_stay_in_root(monkeypatch):
    body = await _drill(
        monkeypatch, ["capped"],
        extra_properties="<DrillthroughCursor></DrillthroughCursor>",
    )

    envelope = ET.fromstring(body)
    response = envelope.find(f"{{{_SOAP}}}Body/{{{_XMLA}}}ExecuteResponse")
    assert [_local(c.tag) for c in response] == ["return", "DrillthroughCursor"]
    root = response.find(f"{{{_XMLA}}}return/{{{_ROWSET}}}root")
    if root is None:
        root = [c for c in response if _local(c.tag) == "return"][0][0]
    assert list(root)[-1].tag == f"{{{_EXC}}}Messages"
    assert list(root)[-1][0].attrib["Description"] == "capped"


# ---------------------------------------------------------------------------
# Capped member list (MDSCHEMA_MEMBERS)
# ---------------------------------------------------------------------------

async def _members(monkeypatch, count):
    async def resolve(*_a, **_k):
        return "model-1", "project-1", None, None

    async def measures(*_a, **_k):
        return [{"name": "amount", "default_agg": "sum"}]

    async def dimensions(*_a, **_k):
        return [{"name": "country", "source": "column"}]

    async def empty(*_a, **_k):
        return []

    async def members(model_id, dimension_name, tenant_slug, jwt_token, *,
                      persona_id=None, limit=None):
        n = count if limit is None else min(count, limit)
        return {"members": [{"name": f"v{i}"} for i in range(n)],
                "levels": [dimension_name]}

    for name, fn in {
        "_resolve_model_id": resolve, "get_model_measures": measures,
        "get_model_dimensions": dimensions, "get_model_hierarchies": empty,
        "list_all_models_for_tenant": empty, "get_dimension_members": members,
    }.items():
        monkeypatch.setattr(xmla_server, name, fn)

    envelope = ET.fromstring(
        f'''<soap:Envelope xmlns:soap="{_SOAP}"><soap:Body>
        <Discover xmlns="{_XMLA}">
          <RequestType>MDSCHEMA_MEMBERS</RequestType>
          <Restrictions><RestrictionList>
            <HIERARCHY_UNIQUE_NAME>[Dimensions].[country]</HIERARCHY_UNIQUE_NAME>
          </RestrictionList></Restrictions>
          <Properties><PropertyList><Catalog>modely</Catalog></PropertyList></Properties>
        </Discover></soap:Body></soap:Envelope>'''
    )
    response = await xmla_server._handle_discover(
        xmla_server._find_method(envelope), tenant_slug="acme-demo",
        jwt_token="token", endpoint_url="http://127.0.0.1:8080/api/v1/xmla/",
        session_id="sid",
    )
    assert response.status_code == 200
    return response.body.decode("utf-8")


@pytest.mark.asyncio
async def test_capped_member_list_warning_is_the_last_child_of_the_rowset_root(monkeypatch):
    monkeypatch.setenv("XMLA_MEMBER_PAGE_LIMIT", "5")
    body = await _members(monkeypatch, 50)

    response, _return, root = _result_parts(body, "DiscoverResponse")
    _assert_messages_last_in_root(response, root, [
        "The member list for 'country' shows only the first 5 members; "
        "more members exist. Use a filter or search to reach the others."
    ])
    assert len([c for c in root if c.tag == f"{{{_ROWSET}}}row"]) >= 5


@pytest.mark.asyncio
async def test_complete_member_list_carries_no_messages_element(monkeypatch):
    monkeypatch.setenv("XMLA_MEMBER_PAGE_LIMIT", "5")
    body = await _members(monkeypatch, 5)

    response, _return, root = _result_parts(body, "DiscoverResponse")
    assert [e for e in response.iter() if _local(e.tag) == "Messages"] == []
    assert _local(list(root)[-1].tag) == "row"


def test_messages_cannot_be_attached_to_a_result_without_a_root():
    with pytest.raises(ValueError, match="no root element"):
        xmla_server._with_root_messages("<return/>", xmla_server._messages_xml(["w"]))
