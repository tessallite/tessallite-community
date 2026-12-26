from __future__ import annotations

import runpy
import threading
import types
import uuid
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from shared.db.models import (
    CollibraObjectMapping,
    SolidatusObjectMapping,
)
from shared.model_snapshot.governance_graph import (
    GovernanceEdge,
    GovernanceGraph,
    GovernanceNode,
)
from src.collibra_client import CollibraUpsertResult
from src.collibra_sync import run_collibra_sync
from src.solidatus_client import SolidatusUpsertResult
from src.solidatus_sync import run_solidatus_sync

from .conftest import (
    TEST_MODEL_ID,
    TEST_PROJECT_ID,
    NOW,
    make_mock_db,
    make_model,
    async_gen_from,
)


def _graph() -> GovernanceGraph:
    return GovernanceGraph(
        nodes=[
            GovernanceNode(
                stable_key="domain.sales",
                object_type="domain",
                object_id="domain-1",
                label="Sales",
            ),
            GovernanceNode(
                stable_key="model.sales",
                object_type="semantic_model",
                object_id="model-1",
                label="Sales Model",
            ),
        ],
        edges=[
            GovernanceEdge(
                stable_key="domain.sales.contains.model.sales",
                source_key="domain.sales",
                target_key="model.sales",
                relationship_type="contains",
            ),
        ],
    )


def _solidatus_conn() -> types.SimpleNamespace:
    return types.SimpleNamespace(
        id=uuid.uuid4(),
        project_id=TEST_PROJECT_ID,
        model_id=TEST_MODEL_ID,
        base_url="https://solidatus.example.com",
        is_active=True,
        encrypted_credentials=b"solidatus-encrypted",
        workspace_id="workspace-1",
        model_ref="model-ref-1",
    )


def _collibra_conn() -> types.SimpleNamespace:
    return types.SimpleNamespace(
        id=uuid.uuid4(),
        project_id=TEST_PROJECT_ID,
        model_id=TEST_MODEL_ID,
        base_url="https://collibra.example.com",
        is_active=True,
        encrypted_credentials=b"collibra-encrypted",
        community_id="community-1",
        domain_id="domain-1",
        asset_type_mapping={},
        relation_type_mapping={},
        responsibility_mapping={},
    )


async def _refresh_defaults(obj):
    if getattr(obj, "id", None) is None:
        obj.id = uuid.uuid4()
    if getattr(obj, "started_at", None) is None:
        obj.started_at = NOW


def _db_for(conn: types.SimpleNamespace):
    db = make_mock_db()
    added = []
    db.add = MagicMock(side_effect=added.append)
    db.commit = AsyncMock()
    db.refresh = AsyncMock(side_effect=_refresh_defaults)

    async def _get(_cls, pk):
        if pk == conn.id:
            return conn
        return None

    db.get = _get
    result = MagicMock()
    result.scalars.return_value.all.return_value = []
    db.execute = AsyncMock(return_value=result)
    return db, added


@pytest.mark.asyncio
@pytest.mark.parametrize("system", ["solidatus", "collibra"])
@pytest.mark.parametrize("operation", ["validate", "sync"])
async def test_inactive_governance_destination_refuses_operational_api(client, system, operation):
    conn = _solidatus_conn() if system == "solidatus" else _collibra_conn()
    conn.is_active = False
    model = make_model()
    db, added = _db_for(conn)
    db.get = AsyncMock(side_effect=lambda cls, pk: model if pk == TEST_MODEL_ID else conn)
    body = {"connection_id": str(conn.id)}
    if operation == "sync":
        body.update(export_draft=True, dry_run=True)
    with (
        patch(f"src.api.{system}.get_tenant_db", async_gen_from(db)),
        patch(f"src.api.{system}.decrypt_credentials", side_effect=AssertionError("inactive credential access")),
        patch(f"src.api.{system}.run_{system}_sync", side_effect=AssertionError("inactive sync")),
    ):
        result = await client.post(f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}/{system}/{operation}", json=body)
    assert result.status_code == 409, result.text
    assert "inactive" in result.json()["detail"]
    assert added == []
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("system", ["solidatus", "collibra"])
async def test_inactive_governance_destination_cannot_start_sync(system):
    from fastapi import HTTPException
    conn = _solidatus_conn() if system == "solidatus" else _collibra_conn()
    conn.is_active = False
    db, added = _db_for(conn)
    owner = run_solidatus_sync if system == "solidatus" else run_collibra_sync
    with (
        patch(f"src.{system}_sync.build_governance_graph", side_effect=AssertionError("inactive graph export")),
        pytest.raises(HTTPException) as error,
    ):
        await owner(db, connection_id=conn.id, project_id=TEST_PROJECT_ID, model_id=TEST_MODEL_ID)
    assert error.value.status_code == 409
    assert added == []
    db.commit.assert_not_awaited()


@pytest.mark.anyio
async def test_solidatus_dry_run_does_not_decrypt_or_push():
    conn = _solidatus_conn()
    db, added = _db_for(conn)

    with (
        patch("src.solidatus_sync.build_governance_graph", AsyncMock(return_value=_graph())),
        patch("src.solidatus_sync.decrypt_token", side_effect=AssertionError("decrypt called")),
        patch("src.solidatus_sync.SolidatusClient", side_effect=AssertionError("client called")),
    ):
        run = await run_solidatus_sync(
            db,
            connection_id=conn.id,
            project_id=TEST_PROJECT_ID,
            model_id=TEST_MODEL_ID,
            dry_run=True,
        )

    assert run.status == "succeeded"
    assert run.nodes_created == 2
    assert run.edges_created == 1
    assert not any(isinstance(obj, SolidatusObjectMapping) for obj in added)


@pytest.mark.anyio
async def test_collibra_dry_run_does_not_decrypt_or_push():
    conn = _collibra_conn()
    db, added = _db_for(conn)

    with (
        patch("src.collibra_sync.build_governance_graph", AsyncMock(return_value=_graph())),
        patch("src.collibra_sync.decrypt_token", side_effect=AssertionError("decrypt called")),
        patch("src.collibra_sync.CollibraClient", side_effect=AssertionError("client called")),
    ):
        run = await run_collibra_sync(
            db,
            connection_id=conn.id,
            project_id=TEST_PROJECT_ID,
            model_id=TEST_MODEL_ID,
            dry_run=True,
        )

    assert run.status == "succeeded"
    assert run.assets_created == 2
    assert run.relations_created == 1
    assert not any(isinstance(obj, CollibraObjectMapping) for obj in added)


@pytest.mark.anyio
async def test_collibra_sync_applies_connection_mapping_to_push_payload():
    captured: dict[str, list] = {}

    class MappingClient:
        def __init__(self, *_args, **_kwargs):
            pass

        async def upsert_assets(self, assets, domain_id: str = ""):
            captured["assets"] = assets
            return CollibraUpsertResult(created=len(assets))

        async def upsert_relations(self, relations):
            captured["relations"] = relations
            return CollibraUpsertResult(created=len(relations))

        async def upsert_responsibilities(self, responsibilities):
            captured["responsibilities"] = responsibilities
            return CollibraUpsertResult(created=len(responsibilities))

    # Use a KPI node carrying an owner: the real exporter only sets `owner`
    # on KPI and downstream-asset nodes (measures/dimensions have no owner
    # column), so this exercises a responsibility the system can actually
    # produce — not a synthetic owner the exporter never emits (F-CSI-05).
    graph = GovernanceGraph(
        nodes=[
            GovernanceNode(
                stable_key="kpi.revenue_attainment",
                object_type="kpi",
                object_id="kpi-1",
                label="Revenue Attainment",
                owner="owner@example.com",
            ),
        ],
        edges=[
            GovernanceEdge(
                stable_key="model.sales.contains.kpi.revenue_attainment",
                source_key="model.sales",
                target_key="kpi.revenue_attainment",
                relationship_type="contains",
            ),
        ],
    )
    conn = _collibra_conn()
    conn.asset_type_mapping = {"kpi": "Business Metric"}
    conn.relation_type_mapping = {"contains": "groups"}
    conn.responsibility_mapping = {"owner": "Data Steward"}
    db, _added = _db_for(conn)

    with (
        patch("src.collibra_sync.build_governance_graph", AsyncMock(return_value=graph)),
        patch("src.collibra_sync.decrypt_token", return_value="plain-token"),
        patch("src.collibra_sync.CollibraClient", MappingClient),
    ):
        run = await run_collibra_sync(
            db,
            connection_id=conn.id,
            project_id=TEST_PROJECT_ID,
            model_id=TEST_MODEL_ID,
            dry_run=False,
        )

    assert run.status == "succeeded"
    assert captured["assets"][0].asset_type == "Business Metric"
    assert captured["relations"][0].relation_type == "groups"
    assert captured["responsibilities"][0].role == "Data Steward"


@pytest.mark.anyio
async def test_solidatus_push_fails_without_real_client_and_decrypts_credentials():
    # Bug-5987 (F-030-03): run_solidatus_sync now RETURNS the persisted
    # failed run instead of raising, so the caller (the /sync endpoint)
    # can report the real run_id instead of a fabricated zero UUID. The
    # underlying "push is not implemented" failure and the persisted
    # failed-run bookkeeping are unchanged — only the raise-vs-return
    # contract changed, so this test now asserts on the returned run.
    conn = _solidatus_conn()
    db, added = _db_for(conn)

    with (
        patch("src.solidatus_sync.build_governance_graph", AsyncMock(return_value=_graph())),
        patch("src.solidatus_sync.decrypt_token", return_value="plain-token") as decrypt_token,
    ):
        run = await run_solidatus_sync(
            db,
            connection_id=conn.id,
            project_id=TEST_PROJECT_ID,
            model_id=TEST_MODEL_ID,
            dry_run=False,
        )

    decrypt_token.assert_called_once_with(conn.encrypted_credentials)
    assert run.status == "failed"
    assert run is added[0]
    assert "Solidatus non-dry-run sync is not implemented" in run.error_message
    assert added[0].status == "failed"
    assert "Solidatus non-dry-run sync is not implemented" in added[0].error_message


@pytest.mark.anyio
async def test_collibra_push_fails_without_real_client_and_decrypts_credentials():
    # Bug-6027 (sibling of Bug-5987): same raise-to-return contract change
    # as the Solidatus case above.
    conn = _collibra_conn()
    db, added = _db_for(conn)

    with (
        patch("src.collibra_sync.build_governance_graph", AsyncMock(return_value=_graph())),
        patch("src.collibra_sync.decrypt_token", return_value="plain-token") as decrypt_token,
    ):
        run = await run_collibra_sync(
            db,
            connection_id=conn.id,
            project_id=TEST_PROJECT_ID,
            model_id=TEST_MODEL_ID,
            dry_run=False,
        )

    decrypt_token.assert_called_once_with(conn.encrypted_credentials)
    assert run.status == "failed"
    assert run is added[0]
    assert "Collibra non-dry-run sync is not implemented" in run.error_message
    assert added[0].status == "failed"
    assert "Collibra non-dry-run sync is not implemented" in added[0].error_message


@pytest.mark.anyio
async def test_solidatus_persists_returned_remote_ids_without_stable_key_fallback():
    class MappingClient:
        def __init__(self, *_args, **_kwargs):
            pass

        async def upsert_nodes(self, nodes, workspace_id: str = ""):
            return SolidatusUpsertResult(
                created=len(nodes),
                object_mappings={
                    "domain.sales": "solidatus-domain-remote",
                    "model.sales": "solidatus-model-remote",
                },
            )

        async def upsert_edges(self, edges, workspace_id: str = ""):
            return SolidatusUpsertResult(
                created=len(edges),
                object_mappings={
                    "domain.sales.contains.model.sales": "solidatus-edge-remote",
                },
            )

    conn = _solidatus_conn()
    db, added = _db_for(conn)

    with (
        patch("src.solidatus_sync.build_governance_graph", AsyncMock(return_value=_graph())),
        patch("src.solidatus_sync.decrypt_token", return_value="plain-token"),
        patch("src.solidatus_sync.SolidatusClient", MappingClient),
    ):
        run = await run_solidatus_sync(
            db,
            connection_id=conn.id,
            project_id=TEST_PROJECT_ID,
            model_id=TEST_MODEL_ID,
            dry_run=False,
        )

    assert run.status == "succeeded"
    mappings = {
        (m.tessallite_object_type, m.tessallite_object_id): m
        for m in added
        if isinstance(m, SolidatusObjectMapping)
    }
    assert mappings[("domain", "domain-1")].solidatus_object_id == "solidatus-domain-remote"
    assert mappings[("semantic_model", "model-1")].solidatus_object_id == "solidatus-model-remote"
    assert mappings[("contains", "domain.sales.contains.model.sales")].solidatus_object_id == "solidatus-edge-remote"
    assert mappings[("domain", "domain-1")].solidatus_object_id != "domain.sales"


@pytest.mark.anyio
async def test_collibra_persists_returned_remote_ids_without_stable_key_fallback():
    class MappingClient:
        def __init__(self, *_args, **_kwargs):
            pass

        async def upsert_assets(self, assets, domain_id: str = ""):
            return CollibraUpsertResult(
                created=len(assets),
                object_mappings={
                    "domain.sales": "collibra-domain-remote",
                    "model.sales": "collibra-model-remote",
                },
            )

        async def upsert_relations(self, relations):
            return CollibraUpsertResult(
                created=len(relations),
                object_mappings={
                    "domain.sales.contains.model.sales": "collibra-relation-remote",
                },
            )

        async def upsert_responsibilities(self, responsibilities):
            return CollibraUpsertResult(created=len(responsibilities))

    conn = _collibra_conn()
    db, added = _db_for(conn)

    with (
        patch("src.collibra_sync.build_governance_graph", AsyncMock(return_value=_graph())),
        patch("src.collibra_sync.decrypt_token", return_value="plain-token"),
        patch("src.collibra_sync.CollibraClient", MappingClient),
    ):
        run = await run_collibra_sync(
            db,
            connection_id=conn.id,
            project_id=TEST_PROJECT_ID,
            model_id=TEST_MODEL_ID,
            dry_run=False,
        )

    assert run.status == "succeeded"
    mappings = {
        (m.tessallite_object_type, m.tessallite_object_id, m.collibra_resource_type): m
        for m in added
        if isinstance(m, CollibraObjectMapping)
    }
    assert mappings[("domain", "domain-1", "asset")].collibra_resource_id == "collibra-domain-remote"
    assert mappings[("semantic_model", "model-1", "asset")].collibra_resource_id == "collibra-model-remote"
    assert (
        mappings[("contains", "domain.sales.contains.model.sales", "relation")].collibra_resource_id
        == "collibra-relation-remote"
    )
    assert mappings[("domain", "domain-1", "asset")].collibra_resource_id != "domain.sales"


@pytest.fixture
def governance_double():
    fixture_path = Path(__file__).resolve().parents[3] / "tests/fixtures/governance_api_double"
    double = runpy.run_path(str(fixture_path / "server.py"))
    @contextmanager
    def serve(vendor):
        catalogue = double["Catalogue"](str(fixture_path / f"{vendor}.json"))
        with ThreadingHTTPServer(("127.0.0.1", 0), double["make_handler"](catalogue)) as server:
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            thread.start()
            try:
                yield f"http://127.0.0.1:{server.server_port}/__double/{vendor}", catalogue
            finally:
                server.shutdown()
                thread.join()

    return serve


@pytest.fixture
def collibra_double_url(governance_double, monkeypatch):
    with governance_double("collibra") as (url, _):
        monkeypatch.setenv("GOVERNANCE_TEST_DOUBLES_ENABLED", "1")
        monkeypatch.setenv("GOVERNANCE_TEST_COLLIBRA_URL", url)
        yield url


@pytest.mark.asyncio
@pytest.mark.parametrize("system,make_connection", [("collibra", _collibra_conn), ("solidatus", _solidatus_conn)])
async def test_governance_double_requires_deployment_approval(client, monkeypatch, governance_double, system, make_connection):
    setting = f"GOVERNANCE_TEST_{system.upper()}_URL"
    flag = "GOVERNANCE_TEST_DOUBLES_ENABLED"
    prefix = f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}/{system}"
    conn = make_connection()
    conn.display_name = "Governance test destination"
    model = make_model()
    db, _ = _db_for(conn)
    db.get = AsyncMock(side_effect=lambda cls, pk: model if pk == TEST_MODEL_ID else conn)
    body = {"connection_id": str(conn.id)}

    with (
        governance_double(system) as (url, catalogue),
        patch(f"src.api.{system}.get_tenant_db", async_gen_from(db)),
        patch(f"src.api.{system}.decrypt_credentials", return_value={"token": "fixture-token"}),
        patch(f"src.api.{system}.audit", new_callable=AsyncMock),
    ):
        conn.base_url = url
        for enabled, approved in [("0", url), ("1", ""), ("1", f"http://other-double.invalid/__double/{system}")]:
            monkeypatch.setenv(flag, enabled)
            monkeypatch.setenv(setting, approved)
            validation = await client.post(f"{prefix}/validate", json=body)
            push = await client.post(f"{prefix}/sync", json={**body, "export_draft": True, "dry_run": False})
            assert validation.status_code == 501, validation.text
            assert push.status_code == 501, push.text
            assert catalogue.requests == []

        monkeypatch.setenv(setting, url)
        validation = await client.post(f"{prefix}/validate", json=body)
        assert validation.status_code == 200, validation.text
        assert validation.json()["ok"] is True
        assert validation.json()["simulated"] is False
        assert [(item["method"], item["path"]) for item in catalogue.requests] == [
            ("GET", f"/__double/{system}/health")
        ]


@pytest.mark.asyncio
async def test_collibra_push_retires_and_restores_responsibilities(collibra_double_url):
    conn = _collibra_conn()
    conn.base_url = collibra_double_url
    conn.responsibility_mapping = {"owner": "Custodian", "steward": "Custodian"}
    db, added = _db_for(conn)
    db.execute.return_value.scalars.return_value.all.side_effect = lambda: [
        row for row in added if isinstance(row, CollibraObjectMapping)
    ]
    graph = _graph()
    report = GovernanceNode(
        stable_key="downstream.report",
        object_type="downstream_asset",
        object_id="report-1",
        label="Sales Report",
        owner="owner@example.com",
        steward="steward@example.com",
    )
    graph.nodes.append(report)
    authority: dict[str, str] = {}

    async def build_graph(*_args, include_downstream_assets, **_kwargs):
        if include_downstream_assets:
            return graph
        return graph.model_copy(update={"nodes": graph.nodes[:-1]})

    async def push_and_export(**options):
        run = await run_collibra_sync(
            db,
            connection_id=conn.id,
            project_id=TEST_PROJECT_ID,
            model_id=TEST_MODEL_ID,
            dry_run=False,
            **options,
        )
        assert run.status == "succeeded", run.error_message
        response = await http.get(conn.base_url + "/export", params={"scope": conn.domain_id})
        response.raise_for_status()
        return {item["kind"]: item for item in response.json()["responsibilities"]}

    with (
        patch("src.collibra_sync.build_governance_graph", build_graph),
        patch("src.governance_helpers.load_metadata_authority", AsyncMock(return_value=authority)),
        patch("src.collibra_sync.decrypt_token", return_value="plain-token"),
    ):
        async with httpx.AsyncClient() as http:
            active = await push_and_export()
            assert {kind: item["user_or_group"] for kind, item in active.items()} == {
                "owner": report.owner,
                "steward": report.steward,
            }
            mappings = {
                row.collibra_resource_id: row for row in added
                if isinstance(row, CollibraObjectMapping) and row.collibra_resource_type == "responsibility"
            }
            assert set(mappings) == {item["external_id"] for item in active.values()}
            assert await push_and_export(include_responsibilities=False) == active
            assert await push_and_export(include_downstream_assets=False) == active
            authority["owner"] = "collibra"
            assert await push_and_export() == active
            assert all(not row.is_deprecated for row in mappings.values())

            owner, steward = report.owner, report.steward
            report.owner = report.steward = None
            assert await push_and_export() == {
                "owner": active["owner"],
                "steward": dict(active["steward"], deprecated=True),
            }
            assert not mappings[active["owner"]["external_id"]].is_deprecated
            assert mappings[active["steward"]["external_id"]].is_deprecated

            authority.clear()
            retired = await push_and_export()
            assert retired == {kind: dict(item, deprecated=True) for kind, item in active.items()}
            assert all(row.is_deprecated for row in mappings.values())

            report.owner, report.steward = owner, steward
            assert await push_and_export() == active
            assert all(not row.is_deprecated for row in mappings.values())
