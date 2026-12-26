"""A project viewer discovers deployed BI metadata under the same identity as version reads."""
from __future__ import annotations

import asyncio
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import Depends, FastAPI
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from shared.auth.middleware import CurrentUser
from shared.auth.jwt import decode_access_token
from shared.db.model_lock import acquire_model_definition_lock
from shared.db.models import (
    DataSource,
    DataTag,
    Dimension,
    HierarchyDefinition,
    HierarchyLevel,
    KPI,
    Measure,
    Model,
    ModelColumn,
    ModelTable,
    ModelVersion,
    NamedQuery,
    Persona,
    PersonaTagRestriction,
    ProjectConnection,
    UserAccessBinding,
)
from shared.model_snapshot.serialiser import snapshot_model
from src.api import _field_surface, dimensions, hierarchies, kpis, measures, named_queries, named_set_visibility, versions
from src.auth.middleware import get_current_user

from .test_kpi_exact_precision_db import _live_http
from .test_persona_policy_reads_db import _wire_db
from .test_versioning_consistency_db import _DB_URL, _isolated_schema, _seed_model

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not _DB_URL, reason="requires PostgreSQL"),
]

SERVICES = Path(__file__).resolve().parents[3]
VIEWER = "bi-reader@example.test"

# Use separate interpreters because the services use the same top-level package name.
ROUTER_PROCESS = """
import asyncio, sys
import uvicorn
from fastapi import Depends, FastAPI
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from shared.auth.middleware import CurrentUser, get_current_user
from shared.auth.jwt import decode_access_token
from shared.db import session
from src.api.routes import router

engine = create_async_engine(sys.argv[1], connect_args={"server_settings": {"search_path": sys.argv[2]}})
factory = async_sessionmaker(engine, expire_on_commit=False)

async def tenant_db(tenant_id):
    assert tenant_id == "catalogue-fixture"
    async with factory() as db:
        yield db

def authenticated(credential: HTTPAuthorizationCredentials = Depends(HTTPBearer())):
    claims = decode_access_token(credential.credentials)
    return CurrentUser(user_id=claims["sub"], email=claims["sub"], role=claims["role"],
                       tenant_id=claims["tenant_id"], raw_token=credential.credentials)

session.get_tenant_db = tenant_db
app = FastAPI()
app.dependency_overrides[get_current_user] = authenticated
app.include_router(router, prefix="/api/v1")

class Server(uvicorn.Server):
    async def startup(self, sockets=None):
        await super().startup(sockets)
        port = self.servers[0].sockets[0].getsockname()[1]
        print(f"http://127.0.0.1:{port}", flush=True)

asyncio.run(Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning", lifespan="off")).serve())
"""

GATEWAY_PROCESS = """
import asyncio, sys
from xml.etree import ElementTree as ET
import asyncpg
import httpx

from src import router_client
from src.dax import xmla_server
from src.jdbc import server as jdbc_server

async def main():
    model_service, query_router, model_id, project_id, version_id, token, expected_type, restriction = sys.argv[1:]
    router_client.settings.MODEL_SERVICE_URL = model_service
    router_client.settings.QUERY_ROUTER_URL = query_router

    async def models(*args, **kwargs):
        return [{"id": model_id, "project_id": project_id, "project_slug": "public", "slug": "sales",
                 "deployed_version_id": version_id}]

    async def empty(*args, **kwargs):
        return []

    async def resolve(catalog, tenant_slug, jwt_token):
        return model_id, project_id, None, version_id

    async def freshness(*args, **kwargs):
        return {"model_id": model_id, "model_slug": "sales", "project_slug": "public", "status": "active",
                "deployed_version_id": version_id, "deploy_epoch": 1, "persona_slug": None, "kpi_fingerprint": "current"}

    router_client.list_all_models_for_tenant = xmla_server.list_all_models_for_tenant = models
    jdbc_server.list_all_models_for_tenant = router_client.list_models_for_project = models
    # The servers import these by name, so stub their bindings as well.
    router_client.get_model_kpis = router_client.get_model_personas = empty
    xmla_server.get_model_kpis = xmla_server.get_model_personas = empty
    xmla_server._resolve_model_id = resolve
    xmla_server.get_kpi_catalogue_freshness = freshness

    async with httpx.AsyncClient() as client:
        snapshot = await client.get(
            f"{model_service}/api/v1/projects/{project_id}/models/{model_id}/versions/{version_id}",
            headers={"Authorization": f"Bearer {token}"},
            params={"include_source_connection_types": "true"},
        )
        assert snapshot.status_code == 403, snapshot.text
        catalogue = await client.get(
            f"{model_service}/api/v1/projects/{project_id}/models/{model_id}/measures",
            headers={"Authorization": f"Bearer {token}"},
            params={"deployed_only": "true"},
        )
        assert catalogue.status_code == 200, catalogue.text
        calculation = next(row for row in catalogue.json() if row["name"] == "double sales")
        assert calculation["expression"] is None

    class ViewerConnection(jdbc_server.PGWireServer):
        async def _authenticate(self, params, reader, writer):
            # The fixture already minted a viewer token. The services still
            # authorize that identity for all metadata requests.
            self._jwt_token = token
            self._tenant_slug, self._project_hint, self._model_id, _ = (
                jdbc_server._parse_database_param(params["database"])
            )
            self._session_user = params["user"]
            return True

        async def _revalidate_session(self):
            return None

    jdbc_server.settings.GATEWAY_ALLOW_INSECURE_TRANSPORT = True
    listener = await asyncio.start_server(
        lambda reader, writer: ViewerConnection().handle_client(reader, writer), "127.0.0.1", 0,
    )
    async with listener:
        client = await asyncpg.connect(
            host="127.0.0.1", port=listener.sockets[0].getsockname()[1],
            # Named Queries are listed on a connection that names its model.
            user="bi-reader@example.test", database="catalogue-fixture/sales", ssl=False,
        )
        try:
            rows = await client.fetch(
                "SELECT table_name, column_name FROM information_schema.columns "
                "WHERE table_name IN ('sales', '@all_sales', '@by_market', '@private_owners') "
                "ORDER BY table_name, column_name"
            )
            assert sorted(tuple(row) for row in rows) == [
                ("@all_sales", "Sales amount"), ("@all_sales", "market"),
                ("@by_market", "market"),
                ("sales", "Sales amount"), ("sales", "double sales"), ("sales", "market"),
            ], rows
            jdbc_type = await client.fetchval(
                "SELECT format_type(atttypid, atttypmod) FROM pg_attribute "
                "WHERE attrelid = 'sales'::regclass AND attname = 'market'"
            )
            assert jdbc_type == expected_type, jdbc_type
        finally:
            await client.close()

    for request_type in ("DBSCHEMA_TABLES", "DBSCHEMA_COLUMNS"):
        discover = ET.fromstring(f'''
            <Discover><RequestType>{request_type}</RequestType>
            <Properties><PropertyList><Catalog>sales</Catalog></PropertyList></Properties></Discover>
        ''')
        response = await xmla_server._handle_discover(discover, "catalogue-fixture", token)
        assert response.status_code == 200, response.body
        named_query_rows = [
            (row.findtext("{*}TABLE_NAME"), row.findtext("{*}COLUMN_NAME"))
            for row in ET.fromstring(response.body).findall(".//{*}row")
            if row.findtext("{*}TABLE_NAME", "").startswith("@")
        ]
        expected = (
            [("@all_sales", "Sales amount"), ("@all_sales", "market"), ("@by_market", "market")]
            if request_type == "DBSCHEMA_COLUMNS"
            else [("@all_sales", None), ("@by_market", None)]
        )
        assert sorted(named_query_rows) == expected, named_query_rows

    discover = ET.fromstring('''
        <Discover><RequestType>MDSCHEMA_MEASURES</RequestType>
        <Properties><PropertyList><Catalog>sales</Catalog></PropertyList></Properties></Discover>
    ''')
    response = await xmla_server._handle_discover(discover, "catalogue-fixture", token)
    assert response.status_code == 200, response.body
    assert any(row.findtext("{*}MEASURE_NAME") == "double sales"
               for row in ET.fromstring(response.body).findall(".//{*}row")), response.body
    assert b'measure("Sales amount") * 2' not in response.body
    measures, dimensions, hierarchies = await xmla_server._load_model_metadata_cached(
        model_id=model_id, project_id=project_id, tenant_slug="catalogue-fixture", jwt_token=token,
        deployed_version_id=version_id,
    )
    market, = dimensions
    assert market["name"] == "market"
    assert market["source_column_id"] is None and market["source_table_alias"] is None
    if restriction == "default-surface":
        hierarchy, = hierarchies
        assert hierarchy["name"] == "Market catalogue"
        from shared.semantic.hierarchy_resolver import resolve_hierarchy_dimension_map

        _, levels, _ = resolve_hierarchy_dimension_map(dimensions, hierarchies)
        assert levels["market catalogue"]["top"] == "market"
        assert hierarchy["levels"][0]["key_attribute"] is None


asyncio.run(main())
"""


def _process_environment(service):
    return {**os.environ, "PYTHONPATH": os.pathsep.join((str(SERVICES / service), str(SERVICES.parent)))}


@asynccontextmanager
async def _query_router(schema):
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-c", ROUTER_PROCESS, _DB_URL, schema,
        cwd=SERVICES / "query-router", env=_process_environment("query-router"),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    )
    try:
        startup = []
        async with asyncio.timeout(30):
            while line := await process.stdout.readline():
                if line.startswith(b"http://127.0.0.1:"):
                    break
                startup.append(line.decode())
            else:
                pytest.fail("".join(startup))
        yield line.decode().strip()
    finally:
        if process.returncode is None:
            process.terminate()
        await process.communicate()


@pytest.mark.parametrize("restriction, connector, native_type, jdbc_type", [
    ("allow-list", "postgresql", "text", "text"),
    ("cls", "postgresql", "text", "text"),
    ("default-surface", "postgresql", "text", "text"),
    ("allow-list", "bigquery", "TIMESTAMP", "timestamp with time zone"),
    ("cls", "snowflake", "INTEGER", "numeric(38,0)"),
])
async def test_viewer_discovers_permitted_jdbc_columns_and_xmla_named_queries(
    monkeypatch, tenant_schema_pool, restriction, connector, native_type, jdbc_type,
):
    from src.auth.local_backend import create_access_token

    async with _isolated_schema(pool=tenant_schema_pool) as (factory, schema):
        async with factory.begin() as db:
            model = await db.get(Model, await _seed_model(db))
            await acquire_model_definition_lock(db, model.id)
            model.slug = "sales"
            connection = ProjectConnection(
                project_id=model.project_id, display_name="Fixture source", connection_type=connector,
                encrypted_credentials=b"unused", config={},
            )
            db.add(connection)
            await db.flush()
            source = DataSource(
                model_id=model.id, source_type="jdbc", display_name="Sales", config={},
                project_connection_id=connection.id,
            )
            db.add(source)
            await db.flush()
            table = ModelTable(
                model_id=model.id, source_id=source.id, table_type="fact",
                physical_name="sales_fixture", alias="sales_fixture", display_name="Sales",
            )
            db.add(table)
            await db.flush()
            allowed = Dimension(name="market", model_id=model.id)
            denied = Dimension(name="owner", model_id=model.id)
            allowed_column = ModelColumn(model_table_id=table.id, column_name="market", data_type=native_type)
            denied_column = ModelColumn(
                model_table_id=table.id, column_name="owner", data_type="text",
                is_hidden=restriction == "default-surface",
            )
            amount_column = ModelColumn(model_table_id=table.id, column_name="amount", data_type="numeric")
            db.add_all([allowed_column, denied_column, amount_column])
            await db.flush()
            allowed.source_column_id = allowed_column.id
            denied.source_column_id = denied_column.id
            db.add_all([
                allowed, denied,
                Measure(model_id=model.id, name="Sales amount", source_column_id=amount_column.id,
                        data_type="numeric", default_agg="sum"),
                Measure(model_id=model.id, name="double sales", display_name="Double sales",
                        measure_type="calculated", expression='measure("Sales amount") * 2',
                        data_type="numeric", default_agg="sum"),
            ])
            await db.flush()
            db.add_all([
                UserAccessBinding(user_identity=VIEWER, project_id=model.project_id, role="viewer"),
                NamedQuery(model_id=model.id, name="all_sales", definition_sql="SELECT * FROM sales",
                           output_columns=[{"name": "*", "type": "string"}]),
                NamedQuery(model_id=model.id, name="by_market", definition_sql="SELECT market FROM sales",
                           output_columns=[{"name": "market", "type": "string"}]),
                NamedQuery(model_id=model.id, name="private_owners", definition_sql="SELECT owner FROM sales",
                           output_columns=[{"name": "owner", "type": "string"}]),
            ])
            if restriction != "default-surface":
                persona = Persona(
                    model_id=model.id, name="Sales reader", slug="sales-reader",
                    audience_roles=["member"],
                    included_dimension_ids=[str(allowed.id)] if restriction == "allow-list" else [],
                )
                db.add(persona)
                if restriction == "cls":
                    tag = DataTag(model_id=model.id, tag_name="Private owner", columns=[denied_column])
                    db.add(tag)
                    await db.flush()
                    db.add(PersonaTagRestriction(persona_id=persona.id, data_tag_id=tag.id))
            if restriction == "default-surface":
                hierarchy = HierarchyDefinition(model_id=model.id, name="Market catalogue", type="explicit")
                db.add(hierarchy)
                await db.flush()
                db.add_all([
                    HierarchyLevel(hierarchy_id=hierarchy.id, name=label, ordinal=ordinal,
                                   key_attribute_id=column.id, key_attribute_source="physical_column")
                    for ordinal, (label, column) in enumerate((("Top", allowed_column), ("Bottom", amount_column)))
                ])
            await db.flush()
            version = ModelVersion(
                model_id=model.id, version_number=1, created_by="model-author@example.test",
                snapshot_json=await snapshot_model(model.id, db),
            )
            db.add(version)
            await db.flush()
            model.deployed_version_id = version.id
            allowed.name = "unpublished_market"

        token = create_access_token(VIEWER, "catalogue-fixture", role="member", expire_minutes=5)

        def authenticated(credential: HTTPAuthorizationCredentials = Depends(HTTPBearer())):
            claims = decode_access_token(credential.credentials)
            return CurrentUser(user_id=claims["sub"], email=claims["sub"], role=claims["role"],
                               tenant_id=claims["tenant_id"], raw_token=credential.credentials)

        _wire_db(monkeypatch, factory, measures, dimensions, hierarchies, versions, named_queries)
        app = FastAPI()
        app.dependency_overrides[get_current_user] = authenticated
        app.include_router(versions.router, prefix="/api/v1")
        app.include_router(named_queries.router, prefix="/api/v1")
        app.include_router(measures.router, prefix="/api/v1")
        app.include_router(dimensions.router, prefix="/api/v1")
        app.include_router(hierarchies.router, prefix="/api/v1")
        async with _live_http(app) as model_http, _query_router(schema) as router_url:
            monkeypatch.setattr(_field_surface, "get_settings", lambda: SimpleNamespace(QUERY_ROUTER_URL=router_url))
            gateway = await asyncio.create_subprocess_exec(
                sys.executable, "-c", GATEWAY_PROCESS, str(model_http.base_url).rstrip("/"), router_url,
                str(model.id), str(model.project_id), str(version.id), token, jdbc_type, restriction,
                cwd=SERVICES / "gateway", env=_process_environment("gateway"),
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            )
            try:
                async with asyncio.timeout(30):
                    output, _ = await gateway.communicate()
                assert gateway.returncode == 0, output.decode()
            finally:
                if gateway.returncode is None:
                    gateway.terminate()
                    await gateway.communicate()

            if restriction == "allow-list" and connector == "postgresql":
                async with factory.begin() as db:
                    await acquire_model_definition_lock(db, model.id)
                    owners = Persona(
                        model_id=model.id, name="Owners", slug="owners", audience_roles=["member"],
                        included_dimension_ids=[str(denied.id)],
                    )
                    other = Persona(model_id=model.id, name="Other", slug="other", audience_roles=["other"])
                    db.add_all([owners, other])

                monkeypatch.setattr(named_queries._settings, "QUERY_ROUTER_URL", router_url)
                monkeypatch.setattr(named_queries, "system_snapshot_get", lambda _key: 30.0)
                model_http.headers["Authorization"] = f"Bearer {token}"
                path = f"/api/v1/projects/{model.project_id}/models/{model.id}/named-queries"
                admitted = {}
                for choice, name in ((persona, "by_market"), (owners, "private_owners")):
                    params = {"persona_id": str(choice.id), "expected_deployed_version_id": str(version.id)}
                    response = await model_http.get(path, params=params)
                    assert response.status_code == 200, response.text
                    rows = {row["name"]: row for row in response.json()}
                    assert set(rows) == {"all_sales", name}
                    detail_path = f"{path}/{rows[name]['id']}"
                    assert (await model_http.get(detail_path, params=params)).json() == rows[name]
                    admitted[choice.id] = detail_path
                for chosen, excluded in ((persona, owners), (owners, persona)):
                    response = await model_http.get(admitted[excluded.id], params={"persona_id": str(chosen.id)})
                    assert response.status_code == 404, response.text
                for endpoint in (path, admitted[persona.id]):
                    for params in ({}, {"persona_id": str(other.id)}):
                        response = await model_http.get(endpoint, params=params)
                        assert response.status_code == 403, response.text


async def test_kpi_catalogue_links_only_to_an_admitted_parent(monkeypatch, tenant_schema_pool):
    from src.auth.local_backend import create_access_token

    async with _isolated_schema(pool=tenant_schema_pool) as (factory, schema):
        async with factory.begin() as db:
            model = await db.get(Model, await _seed_model(db))
            await acquire_model_definition_lock(db, model.id)
            connection = ProjectConnection(
                project_id=model.project_id, display_name="Sales", connection_type="postgresql",
                encrypted_credentials=b"unused", config={},
            )
            db.add(connection)
            await db.flush()
            source = DataSource(
                model_id=model.id, source_type="jdbc", display_name="Sales",
                project_connection_id=connection.id, config={},
            )
            db.add(source)
            await db.flush()
            table = ModelTable(
                model_id=model.id, source_id=source.id, table_type="fact",
                physical_name="sales", alias="sales", display_name="Sales",
            )
            db.add(table)
            await db.flush()
            columns = [ModelColumn(model_table_id=table.id, column_name=name, data_type="numeric")
                       for name in ("revenue", "margin")]
            db.add_all(columns)
            await db.flush()
            revenue, margin = [Measure(model_id=model.id, name=col.column_name, source_column_id=col.id)
                               for col in columns]
            db.add_all([revenue, margin])
            await db.flush()
            persona = Persona(
                model_id=model.id, name="Sales reader", slug="sales-reader",
                audience_roles=["member"], included_measure_ids=[str(revenue.id)],
            )
            allowed_parent = KPI(
                model_id=model.id, name="Sales score", kpi_type="composite",
                expression='measure("margin")', is_deployed=True,
            )
            restricted_parent = KPI(
                model_id=model.id, name="Finance score", kpi_type="composite", is_deployed=True,
            )
            published_parent = KPI(
                model_id=model.id, name="Revenue score", kpi_type="composite",
                expression='measure("revenue")', is_deployed=True,
            )
            db.add_all([
                persona, allowed_parent, restricted_parent, published_parent,
                UserAccessBinding(user_identity=VIEWER, project_id=model.project_id, role="viewer"),
                UserAccessBinding(user_identity="modeller@example.test", project_id=model.project_id, role="modeler"),
            ])
            await db.flush()
            linked = KPI(model_id=model.id, name="Sales revenue", expression='measure("revenue")',
                         parent_kpi_id=allowed_parent.id, weight=0.6, is_deployed=True,
                         goal_measure_id=revenue.id)
            unlinked = KPI(model_id=model.id, name="Finance revenue", expression='measure("revenue")',
                           parent_kpi_id=restricted_parent.id, weight=0.4, is_deployed=True,
                           target_type="static", target_value=100, goal_measure_id=margin.id)
            private_child = KPI(model_id=model.id, name="Margin", expression='measure("margin")',
                                parent_kpi_id=restricted_parent.id, weight=0.6, is_deployed=True)
            published_child = KPI(model_id=model.id, name="Public revenue", expression='measure("revenue")',
                                  parent_kpi_id=published_parent.id, is_deployed=True)
            db.add_all([linked, unlinked, private_child, published_child])
            await db.flush()
            version = ModelVersion(
                model_id=model.id, version_number=1, created_by="modeller@example.test",
                snapshot_json=await snapshot_model(model.id, db),
            )
            db.add(version)
            await db.flush()
            model.deployed_version_id = version.id

        def authenticated(credential: HTTPAuthorizationCredentials = Depends(HTTPBearer())):
            claims = decode_access_token(credential.credentials)
            return CurrentUser(user_id=claims["sub"], email=claims["sub"], role=claims["role"],
                               tenant_id=claims["tenant_id"], raw_token=credential.credentials)

        _wire_db(monkeypatch, factory, kpis)
        app = FastAPI()
        app.dependency_overrides[get_current_user] = authenticated
        app.include_router(kpis.router)
        prefix = f"/projects/{model.project_id}/models/{model.id}/kpis"
        async with _query_router(schema) as router_url, httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test",
        ) as client:
            monkeypatch.setattr(named_set_visibility._settings, "QUERY_ROUTER_URL", router_url)
            for actor in (VIEWER, "modeller@example.test"):
                token = create_access_token(actor, "catalogue-fixture", role="member", expire_minutes=5)
                client.headers["Authorization"] = f"Bearer {token}"
                inventory = await client.get(prefix)
                assert inventory.status_code == 200, inventory.text
                rows = {row["id"]: row for row in inventory.json()}
                denied = await client.get(f"{prefix}/{restricted_parent.id}")
                if actor == VIEWER:
                    assert set(rows) == {
                        str(kpi.id) for kpi in (allowed_parent, linked, unlinked, published_parent, published_child)
                    }
                    assert denied.status_code == 404, denied.text
                else:
                    assert denied.status_code == 200, denied.text
                for parent, name in ((allowed_parent, "margin" if actor != VIEWER else None),
                                     (published_parent, "revenue")):
                    detail = await client.get(f"{prefix}/{parent.id}")
                    assert detail.status_code == 200, detail.text
                    for row in (rows[str(parent.id)], detail.json()):
                        assert row["native_metadata"]["value_measure_name"] == name
                for child in (linked, unlinked):
                    detail = await client.get(f"{prefix}/{child.id}")
                    assert detail.status_code == 200, detail.text
                    parent_id = str(child.parent_kpi_id) if child is linked or actor != VIEWER else None
                    for row in (rows[str(child.id)], detail.json()):
                        assert row["parent_kpi_id"] == parent_id
                        assert row["weight"] == (None if actor == VIEWER else child.weight)
                        assert row["expression"] == (None if actor == VIEWER else child.expression)
                        expected_goal = str(child.goal_measure_id) if child is linked or actor != VIEWER else None
                        assert row["goal_measure_id"] == expected_goal
                        if child is unlinked:
                            assert row["target_value"] == 100
