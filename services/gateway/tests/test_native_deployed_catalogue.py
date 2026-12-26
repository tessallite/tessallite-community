"""Native catalogue identities follow Deploy, while persona stays caller-scoped."""
import httpx
import pytest
from src import router_client as rc


@pytest.mark.asyncio
async def test_newly_deployed_catalogue_is_discovered_during_a_warm_listing(monkeypatch):
    """Bug-12653: a prior browse must not hide a just-published catalogue."""
    from unittest.mock import AsyncMock
    from xml.etree import ElementTree as ET
    from src.dax import xmla_server

    models = [{'id': 'draft', 'slug': 'draft_only', 'deployed_version_id': None}]
    published = {
        'id': '11111111-1111-4111-8111-111111111111', 'slug': 'new_model',
        'display_name': 'New model', 'deployed_version_id': 'version-1',
    }

    def service(request):
        assert request.headers['authorization'] == 'Bearer caller'
        if request.url.path.endswith('/projects'):
            return httpx.Response(200, json=[{'id': 'project', 'slug': 'published'}])
        if request.url.path.endswith('/models'):
            return httpx.Response(200, json=models)
        return httpx.Response(200, json=[])

    real_client = httpx.AsyncClient
    monkeypatch.setattr(rc.httpx, 'AsyncClient', lambda **kw: real_client(
        transport=httpx.MockTransport(service),
    ))
    monkeypatch.setattr(xmla_server, '_load_model_metadata_cached', AsyncMock(return_value=([], [], [])))
    monkeypatch.setattr(xmla_server, 'get_model_field_surface', AsyncMock(return_value={
        'measures': set(), 'dimensions': set(), 'hierarchies': set(),
    }))
    monkeypatch.setattr(xmla_server, 'get_kpi_catalogue_freshness', AsyncMock(return_value={
        'model_id': published['id'], 'model_slug': published['slug'],
        'project_slug': 'published', 'status': 'active',
        'deployed_version_id': published['deployed_version_id'],
        'deploy_epoch': 1, 'persona_slug': None, 'kpi_fingerprint': 'current',
    }))
    rc._reset_metadata_caches_for_tests()
    token = rc.xmla_query_scope.set(None)
    try:
        assert await rc.list_all_models_for_tenant('tenant', 'caller') == []
        models.append(published)
        catalogue = 'tenant__published__new_model'
        request = ET.fromstring(
            '<Discover><RequestType>MDSCHEMA_CUBES</RequestType>'
            '<Properties><PropertyList><Catalog>' + catalogue +
            '</Catalog></PropertyList></Properties></Discover>'
        )
        response = await xmla_server._handle_discover(request, 'tenant', 'caller')
        assert response.status_code == 200, response.body
        root = ET.fromstring(response.body)
        names = [node.text for node in root.iter() if node.tag.endswith('}CATALOG_NAME')]
        assert names == [catalogue]
        models.remove(published)  # The owner's current access listing withdraws it.
        response = await xmla_server._handle_discover(request, 'tenant', 'caller')
        assert response.status_code == 404
    finally:
        rc.xmla_query_scope.reset(token)
        rc._reset_metadata_caches_for_tests()


@pytest.mark.asyncio
@pytest.mark.parametrize('family', ['measures', 'dimensions', 'hierarchies'])
async def test_native_catalogue_ignores_draft_rename_delete_and_add(monkeypatch, family):
    """Bug-17879: both catalogue response shapes carry the published identity."""
    deployed = {'id': 'published', 'name': 'Published name'}
    draft = {'id': 'draft-only', 'name': 'Draft name'}
    catalogue_path = f'/api/v1/projects/project/models/model/{family}'
    detailed = family == 'hierarchies'
    first_path = f'{catalogue_path}/with-levels' if detailed else catalogue_path
    levels = [{'name': 'Year'}]
    seen = []

    def service(request):
        assert request.url.path in {catalogue_path, first_path}
        seen.append(request)
        selected = deployed if request.url.params.get('deployed_only') == 'true' else draft
        if request.url.path.endswith('/with-levels'):
            selected = {**selected, 'levels': levels}
        return httpx.Response(200, json=[selected])

    original = httpx.AsyncClient
    monkeypatch.setattr(rc.httpx, 'AsyncClient', lambda **kwargs: original(transport=httpx.MockTransport(service)))
    fetch = getattr(rc, 'get_model_' + family)
    rows = await fetch('model', 'tenant', 'caller', project_id='project', persona_id='selected-persona')
    assert rows == ([{**deployed, 'levels': levels}] if detailed else [deployed])
    # The deliberate published identity changes only when the producer's
    # deployed set changes. No draft-only field should arrive before that.
    deployed = {'id': 'new-published', 'name': 'New published name'}
    options = {'include_details': False} if detailed else {}
    rows = await fetch('model', 'tenant', 'caller', project_id='project', persona_id='selected-persona', **options)
    assert rows == [deployed]
    assert [request.url.path for request in seen] == [first_path, catalogue_path]
    assert all(request.url.params['deployed_only'] == 'true' for request in seen)
    assert all(request.url.params['persona_id'] == 'selected-persona' for request in seen)


@pytest.mark.asyncio
async def test_native_member_probe_requests_deployed_hierarchy(monkeypatch):
    requests = []
    def service(request):
        requests.append(request)
        return httpx.Response(200, json={'members':[]})
    client = httpx.AsyncClient(transport=httpx.MockTransport(service))
    monkeypatch.setattr(rc.httpx, 'AsyncClient', lambda **kwargs: client)
    await rc.get_hierarchy_preview('model', 'hierarchy', 'tenant', 'caller', project_id='project', persona_id='selected-persona', include_level_counts=False)
    assert requests[0].url.params['deployed_only'] == 'true'
    assert requests[0].url.params['persona_id'] == 'selected-persona'
