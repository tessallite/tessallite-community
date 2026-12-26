"""Lane 15 owner decision: Info measures remain visible and queryable for every persona."""

import re

import pytest
from defusedxml import ElementTree as ET

from src.dax import xmla_server


def _method(kind: str, body: str):
    xml = f'''<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
      <soap:Body><{kind} xmlns="urn:schemas-microsoft-com:xml-analysis">
        {body}<Properties><PropertyList><Catalog>model_restricted</Catalog>
        </PropertyList></Properties>
      </{kind}></soap:Body></soap:Envelope>'''
    return xmla_server._find_method(ET.fromstring(xml))


@pytest.mark.asyncio
async def test_restricted_persona_discovers_and_executes_all_info_measures(monkeypatch):
    """A bound surface with zero model fields still exposes all four Info values."""
    persona = {"id": "restricted", "slug": "restricted", "restricted_column_ids": ["secret"]}
    calls = []

    async def resolve(*_args, **_kwargs):
        return "model-1", "project-1", persona, "version-1"

    async def metadata(**_kwargs):
        return ([{"id": "secret-measure", "name": "secret", "default_agg": "sum"}], [], [])

    async def surface(*_args, **kwargs):
        calls.append(kwargs.get("persona_id"))
        return {"measures": set(), "dimensions": set(), "hierarchies": set()}

    async def models(*_args, **_kwargs):
        return [{"id": "model-1", "project_id": "project-1", "project_slug": "project", "slug": "model_restricted", "trust_meta": {
            "last_refreshed_at": "2026-09-27T12:00:00Z",
            "source_system": "PostgreSQL", "owner": "Owner A",
            "data_refreshed_at": "2026-09-27T10:00:00Z",
        }}]

    async def empty(*_args, **_kwargs):
        return []

    async def slug(*_args, **_kwargs):
        return "model"

    async def freshness(*_args, **_kwargs):
        return {"model_id": "model-1", "model_slug": "model_restricted", "project_slug": "project",
                "status": "active", "deployed_version_id": "version-1",
                "deploy_epoch": 1, "persona_slug": "restricted",
                "kpi_fingerprint": "current"}

    monkeypatch.setattr(xmla_server, "_resolve_model_id", resolve)
    monkeypatch.setattr(xmla_server, "_resolve_model_slug", slug)
    monkeypatch.setattr(xmla_server, "_load_model_metadata_cached", metadata)
    monkeypatch.setattr(xmla_server, "get_model_field_surface", surface)
    monkeypatch.setattr(xmla_server, "list_all_models_for_tenant", models)
    monkeypatch.setattr(xmla_server, "get_model_kpis", empty)
    monkeypatch.setattr(xmla_server, "get_kpi_catalogue_freshness", freshness)

    discovered = await xmla_server._handle_discover(
        _method("Discover", "<RequestType>MDSCHEMA_MEASURES</RequestType>"
                "<Restrictions><RestrictionList/></Restrictions>"),
        tenant_slug="demo", jwt_token="token",
    )
    discover_body = discovered.body.decode()
    assert discovered.status_code == 200, discover_body
    names = re.findall(r"<MEASURE_NAME>([^<]+)</MEASURE_NAME>", discover_body)
    assert set(names) == set(xmla_server._INFO_MEASURES)
    assert len(names) == len(xmla_server._INFO_MEASURES)
    assert "secret" not in names

    for name, value in (
        ("_info_last_refreshed", "2026-09-27T12:00:00Z"),
        ("_info_source_system", "PostgreSQL"),
        ("_info_owner", "Owner A"),
        ("_info_data_refreshed", "2026-09-27T10:00:00Z"),
    ):
        executed = await xmla_server._handle_execute(
            _method("Execute", "<Command><Statement>"
                    f"SELECT {{[Measures].[{name}]}} ON COLUMNS FROM [model]"
                    "</Statement></Command>"),
            tenant_slug="demo", jwt_token="token", session_id="lane15",
        )
        body = executed.body.decode()
        assert executed.status_code == 200, body
        assert value in body
    assert calls == ["restricted"] * 5
