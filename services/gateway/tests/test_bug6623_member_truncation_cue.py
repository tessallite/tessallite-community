"""Bug-6623 sub-item 4: a capped member browse is detectable by the client.

A field with more members than ``XMLA_MEMBER_PAGE_LIMIT`` is served as the
first page only. That used to be logged on the server and nowhere else, so a
filter list looked complete. The MDSCHEMA_MEMBERS response now carries the
same ``Messages``/``Warning`` block the DRILLTHROUGH row cap returns.
"""
from defusedxml import ElementTree as ET
import pytest

from src.dax import xmla_server


def _method(restrictions: str):
    root = ET.fromstring(
        f'''<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
          <soap:Body>
            <Discover xmlns="urn:schemas-microsoft-com:xml-analysis">
              <RequestType>MDSCHEMA_MEMBERS</RequestType>
              <Restrictions><RestrictionList>{restrictions}</RestrictionList></Restrictions>
              <Properties><PropertyList><Catalog>modely</Catalog></PropertyList></Properties>
            </Discover>
          </soap:Body>
        </soap:Envelope>'''
    )
    return xmla_server._find_method(root)


def _install_metadata(monkeypatch):
    async def resolve(*_args, **_kwargs):
        return "model-1", "project-1", None, None

    async def measures(*_args, **_kwargs):
        return [{"name": "amount", "default_agg": "sum"}]

    async def dimensions(*_args, **_kwargs):
        return [{"name": "country", "source": "column"}]

    async def empty(*_args, **_kwargs):
        return []

    monkeypatch.setattr(xmla_server, "_resolve_model_id", resolve)
    monkeypatch.setattr(xmla_server, "get_model_measures", measures)
    monkeypatch.setattr(xmla_server, "get_model_dimensions", dimensions)
    monkeypatch.setattr(xmla_server, "get_model_hierarchies", empty)
    monkeypatch.setattr(xmla_server, "list_all_models_for_tenant", empty)


def _flat_members(monkeypatch, count):
    async def fake(model_id, dimension_name, tenant_slug, jwt_token, *,
                   persona_id=None, limit=None):
        n = count if limit is None else min(count, limit)
        return {"members": [{"name": f"v{i}"} for i in range(n)],
                "levels": [dimension_name]}

    monkeypatch.setattr(xmla_server, "get_dimension_members", fake)


async def _discover(restrictions):
    response = await xmla_server._handle_discover(
        _method(restrictions), tenant_slug="acme-demo", jwt_token="token",
        endpoint_url="http://127.0.0.1:8080/api/v1/xmla/", session_id="sid",
    )
    assert response.status_code == 200
    return response.body.decode("utf-8")


_COUNTRY = "<HIERARCHY_UNIQUE_NAME>[Dimensions].[country]</HIERARCHY_UNIQUE_NAME>"


@pytest.mark.asyncio
async def test_a_capped_member_browse_carries_a_warning(monkeypatch):
    monkeypatch.setenv("XMLA_MEMBER_PAGE_LIMIT", "5")
    _install_metadata(monkeypatch)
    _flat_members(monkeypatch, 50)

    body = await _discover(_COUNTRY)

    assert body.count("<row>") >= 5
    root = ET.fromstring(body)
    exc = "urn:schemas-microsoft-com:xml-analysis:exception"
    warnings = root.findall(f".//{{{exc}}}Messages/{{{exc}}}Warning")
    assert len(warnings) == 1
    assert "The member list for 'country'" in warnings[0].attrib["Description"]
    assert "The member list for 'country'" in body
    assert "first 5 members" in body


@pytest.mark.asyncio
async def test_a_complete_member_list_carries_no_warning(monkeypatch):
    monkeypatch.setenv("XMLA_MEMBER_PAGE_LIMIT", "5")
    _install_metadata(monkeypatch)
    _flat_members(monkeypatch, 5)

    body = await _discover(_COUNTRY)

    assert "<Messages" not in body


@pytest.mark.asyncio
async def test_an_incomplete_owner_domain_carries_a_warning_within_the_page(monkeypatch):
    """Bug-11668: the router's complete=False is never shown as the whole list."""
    monkeypatch.setenv("XMLA_MEMBER_PAGE_LIMIT", "5")
    _install_metadata(monkeypatch)

    async def fake(model_id, dimension_name, tenant_slug, jwt_token, *,
                   persona_id=None, limit=None):
        return {"members": [{"name": f"v{i}"} for i in range(3)],
                "levels": [dimension_name], "complete": False}

    monkeypatch.setattr(xmla_server, "get_dimension_members", fake)

    body = await _discover(_COUNTRY)

    assert "The member list for 'country'" in body
