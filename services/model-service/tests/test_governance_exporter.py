"""Unit tests for the shared governance exporter and export-preview/sync endpoints.

Tests the GovernanceGraph builder and the export-preview + sync API endpoints
for both Solidatus and Collibra routers.
"""
from __future__ import annotations

import types
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.governance_exporter import build_governance_graph
from shared.db.models import LineageMapping, Project
from shared.model_snapshot.governance_graph import GovernanceEdge, GovernanceGraph, GovernanceNode
from shared.model_snapshot.serialiser import _row_to_dict

from .conftest import (
    TEST_PROJECT_ID,
    TEST_MODEL_ID,
    NOW,
    async_gen_from,
    make_mock_db,
    make_model,
    make_project,
)

SOLIDATUS_PREFIX = (
    f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}/solidatus"
)
COLLIBRA_PREFIX = (
    f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}/collibra"
)


def _make_sample_graph() -> GovernanceGraph:
    """Return a small synthetic graph for preview/sync tests."""
    return GovernanceGraph(
        nodes=[
            GovernanceNode(
                stable_key="acme-demo",
                object_type="domain",
                object_id=str(uuid.uuid4()),
                label="Acme Demo",
            ),
            GovernanceNode(
                stable_key="acme-demo.sales",
                object_type="semantic_model",
                object_id=str(uuid.uuid4()),
                label="Sales Analytics",
                status="active",
            ),
            GovernanceNode(
                stable_key="measure.gross_revenue",
                object_type="measure",
                object_id=str(uuid.uuid4()),
                label="Gross Revenue",
                owner="owner@example.com",
            ),
        ],
        edges=[
            GovernanceEdge(
                stable_key="acme-demo.contains.acme-demo.sales",
                source_key="acme-demo",
                target_key="acme-demo.sales",
                relationship_type="contains",
            ),
        ],
    )


def _make_db_for_preview(model, project, conn=None):
    """Build a mock DB that works for export-preview endpoints."""
    db = make_mock_db()

    async def _get(cls, pk):
        if pk == TEST_MODEL_ID:
            return model
        if conn is not None and pk == conn.id:
            return conn
        return None

    db.get = _get
    async def execute(statement):
        result = MagicMock()
        columns = getattr(statement, "column_descriptions", ())
        result.scalar_one_or_none.return_value = (
            project if columns and columns[0]["entity"] is Project else None
        )
        result.scalars.return_value.all.return_value = []
        return result

    db.execute = AsyncMock(side_effect=execute)

    return db


async def _fake_sync_refresh(obj):
    """Populate ORM defaults for sync run objects."""
    if obj.id is None:
        object.__setattr__(obj, "id", uuid.uuid4())
    if getattr(obj, "status", None) is None:
        object.__setattr__(obj, "status", "running")


def _make_db_for_sync(model, project, conn):
    """Build a mock DB that works for sync endpoints."""
    db = make_mock_db()
    db.add = MagicMock()
    db.refresh = AsyncMock(side_effect=_fake_sync_refresh)
    db.commit = AsyncMock()

    async def _get(cls, pk):
        if pk == TEST_MODEL_ID:
            return model
        if pk == conn.id:
            return conn
        return project

    db.get = _get
    async def execute(statement):
        result = MagicMock()
        columns = getattr(statement, "column_descriptions", ())
        result.scalar_one_or_none.return_value = (
            project if columns and columns[0]["entity"] is Project else None
        )
        result.scalars.return_value.all.return_value = []
        return result

    db.execute = AsyncMock(side_effect=execute)

    return db


def _make_solidatus_conn(conn_id=None):
    return types.SimpleNamespace(
        id=conn_id or uuid.uuid4(),
        project_id=TEST_PROJECT_ID,
        model_id=TEST_MODEL_ID,
        display_name="Solidatus Dev",
        base_url="https://solidatus.example.com",
        auth_type="bearer_token",
        encrypted_credentials=b"enc",
        workspace_id="ws-123",
        model_ref="tessallite-sales",
        sync_scope="model",
        is_active=True,
        created_at=NOW,
        updated_at=NOW,
    )


def _make_collibra_conn(conn_id=None):
    return types.SimpleNamespace(
        id=conn_id or uuid.uuid4(),
        project_id=TEST_PROJECT_ID,
        model_id=TEST_MODEL_ID,
        display_name="Collibra Prod",
        base_url="https://company.collibra.com",
        auth_type="bearer_token",
        encrypted_credentials=b"enc",
        community_id="community-123",
        domain_id="domain-456",
        asset_type_mapping={},
        relation_type_mapping={},
        responsibility_mapping={},
        sync_scope="model",
        sync_mode="rest_api",
        is_active=True,
        created_at=NOW,
        updated_at=NOW,
    )


def _make_exporter_snapshot() -> tuple[dict, dict[str, str]]:
    ids = {
        "source": str(uuid.uuid4()),
        "table": str(uuid.uuid4()),
        "visible_col": str(uuid.uuid4()),
        "hidden_col": str(uuid.uuid4()),
        "visible_dim": str(uuid.uuid4()),
        "attribute": str(uuid.uuid4()),
        "target": str(uuid.uuid4()),
        "hidden_dim": str(uuid.uuid4()),
        "visible_measure": str(uuid.uuid4()),
        "hidden_measure": str(uuid.uuid4()),
        "kpi": str(uuid.uuid4()),
        "glossary": str(uuid.uuid4()),
        "tag": str(uuid.uuid4()),
    }
    visible_lineage = LineageMapping(
        id=uuid.uuid4(),
        model_id=TEST_MODEL_ID,
        semantic_field_name="gross_revenue",
        semantic_field_type="measure",
        aggregate_col_id=None,
        source_column_id=uuid.UUID(ids["visible_col"]),
    )
    hidden_lineage = LineageMapping(
        id=uuid.uuid4(),
        model_id=TEST_MODEL_ID,
        semantic_field_name="internal_margin",
        semantic_field_type="measure",
        aggregate_col_id=None,
        source_column_id=uuid.UUID(ids["hidden_col"]),
    )
    return {
        "model": {
            "id": str(TEST_MODEL_ID),
            "slug": "sales",
            "display_name": "Sales Model",
            "status": "active",
        },
        "data_sources": [
            {"id": ids["source"], "display_name": "Source", "source_type": "postgres"},
        ],
        "data_targets": [{"id": ids["target"], "display_name": "Reporting store", "target_type": "postgresql"}],
        "tables": [
            {
                "id": ids["table"],
                "source_id": ids["source"],
                "physical_name": "orders",
            },
        ],
        "columns": [
            {
                "id": ids["visible_col"],
                "model_table_id": ids["table"],
                "column_name": "revenue",
                "data_type": "numeric",
                "is_hidden": False,
            },
            {
                "id": ids["hidden_col"],
                "model_table_id": ids["table"],
                "column_name": "internal_margin",
                "data_type": "numeric",
                "is_hidden": True,
            },
        ],
        "user_defined_attributes": [{"id": ids["attribute"], "expression": "revenue * 2"}],
        "uda_column_refs": [{"attribute_id": ids["attribute"], "column_id": ids["visible_col"]}],
        "dimensions": [
            {
                "id": ids["visible_dim"],
                "name": "Revenue Band",
                "display_name": "Revenue Band",
                "user_defined_attribute_id": ids["attribute"],
            },
            {
                "id": ids["hidden_dim"],
                "name": "Internal Segment",
                "display_name": "Internal Segment",
                "source_column_id": ids["hidden_col"],
            },
        ],
        "measures": [
            {
                "id": ids["visible_measure"],
                "name": "gross_revenue",
                "display_name": "Gross Revenue",
                "source_column_id": ids["visible_col"],
            },
            {
                "id": ids["hidden_measure"],
                "name": "internal_margin",
                "display_name": "Internal Margin",
                "source_column_id": ids["hidden_col"],
            },
        ],
        "kpis": [
            {
                "id": ids["kpi"],
                "name": "revenue_attainment",
                "display_name": "Revenue Attainment",
                "target_measure_id": ids["visible_measure"],
                "business_definition": {
                    "formula": {"measure_id": ids["visible_measure"]},
                },
                "certification_status": "certified",
                "owner_user_id": "owner@example.com",
            },
        ],
        "glossary_entries": [
            {
                "id": ids["glossary"],
                "term": "Revenue",
                "definition": "Recognized revenue.",
                "status": "approved",
                "source": "llm_approved",
                "synonyms": [{"synonym": "Turnover"}],
                "attachments": [
                    {
                        "target_type": "measure",
                        "target_id": ids["visible_measure"],
                    },
                    {
                        "target_type": "measure",
                        "target_id": ids["hidden_measure"],
                    },
                ],
            },
            {"id": str(uuid.uuid4()), "term": "Rejected", "status": "rejected"},
            {"id": str(uuid.uuid4()), "term": "Proposed", "status": "pending_review"},
            {"id": str(uuid.uuid4()), "term": "Previous", "status": "approved", "superseded_by": ids["glossary"]},
        ],
        "data_tags": [
            {
                "id": ids["tag"],
                "tag_name": "Sensitive",
                "column_ids": [ids["visible_col"], ids["hidden_col"]],
            },
        ],
        "lineage_mappings": [
            _row_to_dict(visible_lineage),
            _row_to_dict(hidden_lineage),
        ],
    }, ids


def _make_db_for_exporter(model, project, version=None):
    db = make_mock_db()

    async def _get(cls, pk):
        if cls.__name__ == "Model":
            return model
        if cls.__name__ == "Project":
            return project
        if cls.__name__ == "ModelVersion":
            return version
        return None

    db.get = _get
    return db


class TestBuildGovernanceGraph:
    @pytest.mark.anyio
    async def test_uses_deployed_snapshot_by_default(self):
        deployed_version_id = uuid.uuid4()
        model = make_model()
        model.deployed_version_id = deployed_version_id
        project = make_project()
        snap, ids = _make_exporter_snapshot()
        version = types.SimpleNamespace(
            id=deployed_version_id,
            model_id=TEST_MODEL_ID,
            snapshot_json=snap,
        )
        db = _make_db_for_exporter(model, project, version)
        # Aggregates are not part of a version. A version stored by an earlier
        # release still lists some; the export shows the ones the model has now.
        stale_id, current_id = str(uuid.uuid4()), str(uuid.uuid4())
        snap["aggregates"] = [
            {"id": stale_id, "physical_table_name": "agg_in_the_old_version"}
        ]
        current = [{"id": current_id, "physical_table_name": "agg_now", "status": "fresh"}]

        with (
            patch("src.governance_exporter.consistent_snapshot", AsyncMock()) as draft_snapshot,
            patch(
                "src.governance_exporter.snapshot_aggregates",
                AsyncMock(return_value=(current, [])),
            ),
        ):
            graph = await build_governance_graph(
                db,
                project_id=TEST_PROJECT_ID,
                model_id=TEST_MODEL_ID,
                project_slug=project.slug,
                model_slug=model.slug,
                include_downstream_assets=False,
                export_draft=False,
            )

        draft_snapshot.assert_not_called()
        assert any(n.object_id == ids["visible_measure"] for n in graph.nodes)
        aggregate_ids = {n.object_id for n in graph.nodes if n.object_type == "aggregate"}
        assert aggregate_ids == {current_id}

    @pytest.mark.anyio
    async def test_hidden_objects_lineage_glossary_and_kpi_edges(self):
        """Bug-14579, Bug-14580, Bug-14751: Map current glossary and declared snapshot lineage."""
        model = make_model()
        project = make_project()
        snap, ids = _make_exporter_snapshot()
        db = _make_db_for_exporter(model, project)

        with patch("src.governance_exporter.consistent_snapshot", AsyncMock(return_value=snap)):
            graph = await build_governance_graph(
                db,
                project_id=TEST_PROJECT_ID,
                model_id=TEST_MODEL_ID,
                project_slug=project.slug,
                model_slug=model.slug,
                include_downstream_assets=False,
                include_hidden_objects=False,
                export_draft=True,
            )

        node_keys = {node.stable_key for node in graph.nodes}
        object_ids = {node.object_id for node in graph.nodes}
        edge_keys = {
            (edge.source_key, edge.target_key, edge.relationship_type)
            for edge in graph.edges
        }
        assert (f"source.{ids['source']}", f"table.{ids['table']}", "contains_table") in edge_keys
        assert (f"column.{ids['visible_col']}", f"dimension.{ids['visible_dim']}", "defines_dimension") in edge_keys
        terms = [node for node in graph.nodes if node.object_type == "glossary_term"]
        assert [term.label for term in terms] == ["Revenue"]
        assert terms[0].properties == {"provenance": "llm_approved", "synonyms": ["Turnover"]}
        dimension = next(node for node in graph.nodes if node.object_id == ids["visible_dim"])
        assert dimension.properties["calc_expression"] == "revenue * 2"
        tag = next(node for node in graph.nodes if node.object_type == "data_tag")
        assert tag.label == "Sensitive"
        target = next(node for node in graph.nodes if node.object_type == "data_target")
        assert target.properties == {"target_type": "postgresql"}
        assert ids["hidden_col"] not in object_ids
        assert ids["hidden_dim"] not in object_ids
        assert ids["hidden_measure"] not in object_ids
        assert (
            f"column.{ids['visible_col']}",
            f"measure.{ids['visible_measure']}",
            "feeds_semantic_field",
        ) in edge_keys
        assert (
            f"column.{ids['hidden_col']}",
            f"measure.{ids['hidden_measure']}",
            "feeds_semantic_field",
        ) not in edge_keys
        assert all(
            edge.source_key in node_keys and edge.target_key in node_keys
            for edge in graph.edges
        )
        assert any(
            edge.relationship_type == "governed_by_term"
            and edge.source_key == f"measure.{ids['visible_measure']}"
            for edge in graph.edges
        )
        assert any(
            edge.relationship_type == "uses_measure"
            and edge.source_key == f"kpi.{ids['kpi']}"
            and edge.target_key == f"measure.{ids['visible_measure']}"
            for edge in graph.edges
        )

    @pytest.mark.anyio
    async def test_duplicate_lineage_edges_are_deduped(self):
        # Bug-6493: two lineage mappings that resolve to the same
        # (source column -> semantic field) pair — differing only on a
        # non-key property like aggregate_col_id — must collapse to a single
        # edge so counts are not inflated and a live push does not violate the
        # object-mapping unique constraint on the edge stable key.
        model = make_model()
        project = make_project()
        snap, ids = _make_exporter_snapshot()
        dup = dict(snap["lineage_mappings"][0])
        dup["id"] = str(uuid.uuid4())
        dup["aggregate_col_id"] = str(uuid.uuid4())
        snap["lineage_mappings"].append(dup)

        with patch("src.governance_exporter.consistent_snapshot", AsyncMock(return_value=snap)):
            graph = await build_governance_graph(
                db=_make_db_for_exporter(model, project),
                project_id=TEST_PROJECT_ID,
                model_id=TEST_MODEL_ID,
                project_slug=project.slug,
                model_slug=model.slug,
                include_hidden_objects=True,
                export_draft=True,
            )

        edge_keys = [edge.stable_key for edge in graph.edges]
        assert len(edge_keys) == len(set(edge_keys)), "edge stable keys must be unique"
        feeds = [
            e for e in graph.edges
            if e.source_key == f"column.{ids['visible_col']}"
            and e.target_key == f"measure.{ids['visible_measure']}"
            and e.relationship_type == "feeds_semantic_field"
        ]
        assert len(feeds) == 1

    @pytest.mark.anyio
    async def test_can_exclude_business_assets(self):
        model = make_model()
        project = make_project()
        snap, _ = _make_exporter_snapshot()
        db = _make_db_for_exporter(model, project)

        with patch("src.governance_exporter.consistent_snapshot", AsyncMock(return_value=snap)):
            graph = await build_governance_graph(
                db,
                project_id=TEST_PROJECT_ID,
                model_id=TEST_MODEL_ID,
                project_slug=project.slug,
                model_slug=model.slug,
                include_business_assets=False,
                include_downstream_assets=False,
                export_draft=True,
            )

        node_types = {node.object_type for node in graph.nodes}
        assert "measure" not in node_types
        assert "dimension" not in node_types
        assert "kpi" not in node_types
        assert "glossary_term" not in node_types

    @pytest.mark.anyio
    async def test_owner_populated_only_on_kpi_and_downstream_nodes(self):
        """Regression for F-CSI-05.

        The real exporter sets ``owner`` only on KPI and downstream-asset
        nodes (the two object types that carry an explicit owner column).
        Measures and dimensions have no owner column, so they must never
        receive an owner — otherwise the Collibra mapper would emit
        responsibilities the system cannot actually produce.
        """
        model = make_model()
        project = make_project()
        snap, ids = _make_exporter_snapshot()
        db = _make_db_for_exporter(model, project)

        with patch("src.governance_exporter.consistent_snapshot", AsyncMock(return_value=snap)):
            graph = await build_governance_graph(
                db,
                project_id=TEST_PROJECT_ID,
                model_id=TEST_MODEL_ID,
                project_slug=project.slug,
                model_slug=model.slug,
                include_downstream_assets=False,
                export_draft=True,
            )

        by_id = {node.object_id: node for node in graph.nodes}
        # KPI carries its owner (from owner_user_id).
        assert by_id[ids["kpi"]].owner == "owner@example.com"
        # Measures and dimensions never carry an owner.
        for node in graph.nodes:
            if node.object_type in ("measure", "dimension"):
                assert node.owner is None, (
                    f"{node.object_type} {node.label} unexpectedly carries an owner"
                )
        # Only KPI (and downstream assets, excluded here) yields owner.
        owner_types = {n.object_type for n in graph.nodes if n.owner}
        assert owner_types == {"kpi"}


class TestEdgeConsumedBySplit:
    """Bug-6557: EDGE_CONSUMED_BY must be split into two distinct edge types
    so downstream lineage consumers can distinguish model-level from
    column-level consumption."""

    @pytest.mark.anyio
    async def test_consumed_by_model_and_column_edges(self):
        """Verify model->asset uses consumed_by_model and asset->column uses
        consumed_by_column."""
        model = make_model()
        project = make_project()
        snap, ids = _make_exporter_snapshot()
        db = _make_db_for_exporter(model, project)

        da_id = uuid.uuid4()
        da = types.SimpleNamespace(
            id=da_id,
            model_id=TEST_MODEL_ID,
            asset_name="Power BI Report",
            asset_type="report",
            asset_url="https://example.com/report",
            owner="analyst@example.com",
            notes="Main dashboard",
            created_at=NOW,
        )

        # Mock downstream asset queries. The exporter calls db.execute twice
        # in the downstream-asset section: once for the assets, once for the
        # column links. We need to intercept both.
        da_execute_calls = []

        async def _execute_side_effect(stmt, *a, **kw):
            da_execute_calls.append(stmt)
            call_idx = len(da_execute_calls)
            if call_idx == 1:
                # First call in downstream block: DownstreamAsset query
                result = MagicMock()
                result.scalars.return_value.all.return_value = [da]
                return result
            elif call_idx == 2:
                # Second call: column link query
                result = MagicMock()
                result.all.return_value = [
                    (da_id, uuid.UUID(ids["visible_col"])),
                ]
                return result
            # Default (should not reach here)
            result = MagicMock()
            result.scalars.return_value.all.return_value = []
            result.all.return_value = []
            return result

        db.execute = AsyncMock(side_effect=_execute_side_effect)

        with patch("src.governance_exporter.consistent_snapshot", AsyncMock(return_value=snap)):
            graph = await build_governance_graph(
                db,
                project_id=TEST_PROJECT_ID,
                model_id=TEST_MODEL_ID,
                project_slug=project.slug,
                model_slug=model.slug,
                include_downstream_assets=True,
                include_business_assets=True,
                export_draft=True,
            )

        edge_types = {
            (e.source_key, e.target_key, e.relationship_type)
            for e in graph.edges
        }

        # model -> downstream asset: consumed_by_model
        da_key = f"downstream.{da_id}"
        model_key = f"{project.slug}.{model.slug}"
        model_to_da = [
            e for e in graph.edges
            if e.target_key == da_key and e.relationship_type == "consumed_by_model"
        ]
        assert len(model_to_da) == 1, (
            f"Expected one consumed_by_model edge to {da_key}, got {model_to_da}"
        )

        # downstream asset -> column: consumed_by_column
        col_key = f"column.{ids['visible_col']}"
        da_to_col = [
            e for e in graph.edges
            if e.source_key == da_key
            and e.target_key == col_key
            and e.relationship_type == "consumed_by_column"
        ]
        assert len(da_to_col) == 1, (
            f"Expected one consumed_by_column edge from {da_key}, got {da_to_col}"
        )

        # The old ambiguous "consumed_by" must not appear.
        old_consumed_by = [
            e for e in graph.edges
            if e.relationship_type == "consumed_by"
        ]
        assert old_consumed_by == [], (
            f"Old ambiguous consumed_by edges still present: {old_consumed_by}"
        )


# ------------------------------------------------------------------ #
# POST /solidatus/export-preview
# ------------------------------------------------------------------ #


class TestSolidatusExportPreview:
    @pytest.mark.anyio
    async def test_preview_returns_counts(self, client):
        model = make_model()
        project = make_project()
        db = _make_db_for_preview(model, project)
        graph = _make_sample_graph()

        with patch("src.api.solidatus.get_tenant_db", async_gen_from(db)), \
             patch("src.api.solidatus.build_governance_graph", AsyncMock(return_value=graph)):
            resp = await client.post(
                f"{SOLIDATUS_PREFIX}/export-preview",
                json={"include_technical": True, "export_draft": True},
            )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["nodes_total"] == 3
        assert data["edges_total"] == 1
        assert "domain" in data["by_type"]
        assert data["by_type"]["domain"] == 1
        assert data["by_type"]["measure"] == 1

    @pytest.mark.anyio
    async def test_preview_with_scoped_options(self, client):
        model = make_model()
        project = make_project()
        db = _make_db_for_preview(model, project)
        graph = _make_sample_graph()

        with patch("src.api.solidatus.get_tenant_db", async_gen_from(db)), \
             patch("src.api.solidatus.build_governance_graph", AsyncMock(return_value=graph)):
            resp = await client.post(
                f"{SOLIDATUS_PREFIX}/export-preview",
                json={
                    "include_technical": False,
                    "include_aggregates": False,
                    "include_downstream_assets": False,
                    "include_glossary": False,
                    "include_security_tags": False,
                    "export_draft": True,
                },
            )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["nodes_total"] == 3

    @pytest.mark.anyio
    async def test_preview_accepts_connection_id(self, client):
        conn = _make_solidatus_conn()
        model = make_model()
        project = make_project()
        db = _make_db_for_preview(model, project, conn)
        graph = _make_sample_graph()

        with patch("src.api.solidatus.get_tenant_db", async_gen_from(db)), \
             patch("src.api.solidatus.build_governance_graph", AsyncMock(return_value=graph)):
            resp = await client.post(
                f"{SOLIDATUS_PREFIX}/export-preview",
                json={
                    "connection_id": str(conn.id),
                    "include_technical": True,
                    "export_draft": True,
                },
            )

        assert resp.status_code == 200, resp.text
        assert resp.json()["nodes_total"] == 3

    @pytest.mark.anyio
    async def test_preview_blocks_undeployed_model_by_default(self, client):
        model = make_model()
        project = make_project()
        db = _make_db_for_preview(model, project)

        with patch("src.api.solidatus.get_tenant_db", async_gen_from(db)), \
             patch("src.api.solidatus.build_governance_graph", AsyncMock()) as build_graph:
            resp = await client.post(
                f"{SOLIDATUS_PREFIX}/export-preview",
                json={"include_technical": True},
            )

        assert resp.status_code == 409
        build_graph.assert_not_called()


# ------------------------------------------------------------------ #
# POST /collibra/export-preview
# ------------------------------------------------------------------ #


class TestCollibraExportPreview:
    @pytest.mark.anyio
    async def test_preview_returns_counts(self, client):
        model = make_model()
        project = make_project()
        db = _make_db_for_preview(model, project)
        graph = _make_sample_graph()

        with patch("src.api.collibra.get_tenant_db", async_gen_from(db)), \
             patch("src.api.collibra.build_governance_graph", AsyncMock(return_value=graph)):
            resp = await client.post(
                f"{COLLIBRA_PREFIX}/export-preview",
                json={
                    "include_business_assets": True,
                    "include_technical_assets": True,
                    "export_draft": True,
                },
            )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["assets_total"] == 3
        assert data["relations_total"] == 1
        assert data["attributes_total"] > 0
        assert data["responsibilities_total"] == 1
        assert "Data Domain" in data["by_asset_type"]
        assert data["by_asset_type"]["Data Domain"] == 1
        assert data["by_asset_type"]["Metric"] == 1

    @pytest.mark.anyio
    async def test_preview_with_scoped_options(self, client):
        model = make_model()
        project = make_project()
        db = _make_db_for_preview(model, project)
        graph = _make_sample_graph()

        with patch("src.api.collibra.get_tenant_db", async_gen_from(db)), \
             patch("src.api.collibra.build_governance_graph", AsyncMock(return_value=graph)):
            resp = await client.post(
                f"{COLLIBRA_PREFIX}/export-preview",
                json={
                    "include_business_assets": True,
                    "include_technical_assets": False,
                    "include_hidden_objects": False,
                    "include_glossary": False,
                    "include_downstream_assets": False,
                    "include_aggregates": False,
                    "include_data_tags": False,
                    "include_responsibilities": False,
                    "export_draft": True,
                },
            )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["assets_total"] == 3
        assert data["relations_total"] == 1
        assert data["responsibilities_total"] == 0

    @pytest.mark.anyio
    async def test_preview_applies_connection_mapping(self, client):
        conn = _make_collibra_conn()
        conn.asset_type_mapping = {"measure": "Business Metric"}
        model = make_model()
        project = make_project()
        db = _make_db_for_preview(model, project, conn)
        graph = _make_sample_graph()

        with patch("src.api.collibra.get_tenant_db", async_gen_from(db)), \
             patch("src.api.collibra.build_governance_graph", AsyncMock(return_value=graph)):
            resp = await client.post(
                f"{COLLIBRA_PREFIX}/export-preview",
                json={
                    "connection_id": str(conn.id),
                    "include_business_assets": True,
                    "include_technical_assets": True,
                    "export_draft": True,
                },
            )

        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["by_asset_type"]["Business Metric"] == 1
        assert "Metric" not in data["by_asset_type"]

    @pytest.mark.anyio
    async def test_preview_blocks_undeployed_model_by_default(self, client):
        model = make_model()
        project = make_project()
        db = _make_db_for_preview(model, project)

        with patch("src.api.collibra.get_tenant_db", async_gen_from(db)), \
             patch("src.api.collibra.build_governance_graph", AsyncMock()) as build_graph:
            resp = await client.post(
                f"{COLLIBRA_PREFIX}/export-preview",
                json={"include_business_assets": True},
            )

        assert resp.status_code == 409
        build_graph.assert_not_called()


# ------------------------------------------------------------------ #
# POST /solidatus/sync
# ------------------------------------------------------------------ #


class TestSolidatusSync:
    @pytest.mark.anyio
    async def test_dry_run_sync(self, client):
        conn = _make_solidatus_conn()
        model = make_model()
        model.deployed_version_id = uuid.uuid4()
        project = make_project()
        db = _make_db_for_sync(model, project, conn)
        graph = _make_sample_graph()

        with patch("src.api.solidatus.get_tenant_db", async_gen_from(db)), \
             patch("src.api.solidatus.audit", new_callable=AsyncMock) as audit_mock, \
             patch("src.solidatus_sync.build_governance_graph", AsyncMock(return_value=graph)):
            resp = await client.post(
                f"{SOLIDATUS_PREFIX}/sync",
                json={
                    "connection_id": str(conn.id),
                    "dry_run": True,
                },
            )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["status"] == "succeeded"
        assert data["nodes_total"] == 3
        assert data["edges_total"] == 1
        # Dry run: reports what WOULD be created (all nodes/edges are new)
        assert data["nodes_created"] == 3
        assert data["edges_created"] == 1
        audit_mock.assert_awaited_once()
        assert audit_mock.await_args.kwargs["action"] == "solidatus.sync.trigger"
        assert audit_mock.await_args.kwargs["target_id"] == conn.id

    def test_sync_request_has_one_mode_control(self):
        """Bug-7520: dry_run is the only mode control, as for Collibra."""
        from shared.schemas.pydantic_models import SolidatusSyncRequest

        assert "mode" not in SolidatusSyncRequest.model_fields
        assert SolidatusSyncRequest.model_fields["dry_run"].default is False

    @pytest.mark.anyio
    async def test_push_mode_rejected_at_api_boundary(self, client):
        """Bug-5987 (F-030-03): live push always fails (the real Solidatus
        API contract is unavailable). A direct API caller requesting
        a push (dry_run=false) must be rejected up front with a clear 501, not run
        the full sync cycle only to fail at the final upsert step and
        return a response with a fabricated run_id."""
        conn = _make_solidatus_conn()
        model = make_model()
        model.deployed_version_id = uuid.uuid4()
        project = make_project()
        db = _make_db_for_sync(model, project, conn)

        with patch("src.api.solidatus.get_tenant_db", async_gen_from(db)):
            resp = await client.post(
                f"{SOLIDATUS_PREFIX}/sync",
                json={"connection_id": str(conn.id), "dry_run": False},
            )
        assert resp.status_code == 501, resp.text
        assert resp.json()["detail"]["code"] == "solidatus_push_not_implemented"


# ------------------------------------------------------------------ #
# POST /collibra/sync
# ------------------------------------------------------------------ #


class TestCollibraSync:
    @pytest.mark.anyio
    async def test_dry_run_sync(self, client):
        conn = _make_collibra_conn()
        model = make_model()
        model.deployed_version_id = uuid.uuid4()
        project = make_project()
        db = _make_db_for_sync(model, project, conn)
        graph = _make_sample_graph()

        with patch("src.api.collibra.get_tenant_db", async_gen_from(db)), \
             patch("src.api.collibra.audit", new_callable=AsyncMock) as audit_mock, \
             patch("src.collibra_sync.build_governance_graph", AsyncMock(return_value=graph)):
            resp = await client.post(
                f"{COLLIBRA_PREFIX}/sync",
                json={
                    "connection_id": str(conn.id),
                    "dry_run": True,
                },
            )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["status"] == "succeeded"
        assert data["assets_total"] == 3
        assert data["relations_total"] == 1
        # Dry run: reports what WOULD be created (all assets/relations are new)
        assert data["assets_created"] == 3
        assert data["relations_created"] == 1
        audit_mock.assert_awaited_once()
        assert audit_mock.await_args.kwargs["action"] == "collibra.sync.trigger"
        assert audit_mock.await_args.kwargs["target_id"] == conn.id

    @pytest.mark.anyio
    async def test_sync_contract_drops_unsupported_scope_flags(self, client):
        """F-CSI-04: /sync no longer advertises options it cannot honor.

        ``include_business_assets`` and ``include_hidden_objects`` were
        advertised but always dropped (the sync path forces them True), so
        they were removed from the request schema. They are no longer part
        of the contract, and a sync without them succeeds normally.
        """
        from shared.schemas.pydantic_models import CollibraSyncRequest

        fields = CollibraSyncRequest.model_fields
        assert "include_business_assets" not in fields
        assert "include_hidden_objects" not in fields

        conn = _make_collibra_conn()
        model = make_model()
        model.deployed_version_id = uuid.uuid4()
        project = make_project()
        db = _make_db_for_sync(model, project, conn)
        graph = _make_sample_graph()

        with patch("src.api.collibra.get_tenant_db", async_gen_from(db)), \
             patch("src.api.collibra.audit", new_callable=AsyncMock), \
             patch("src.collibra_sync.build_governance_graph", AsyncMock(return_value=graph)):
            resp = await client.post(
                f"{COLLIBRA_PREFIX}/sync",
                json={
                    "connection_id": str(conn.id),
                    "dry_run": True,
                    "include_responsibilities": False,
                },
            )

        # include_responsibilities=false is now honored (consistent with
        # /export-preview), not rejected with a 422.
        assert resp.status_code == 200, resp.text
        assert resp.json()["status"] == "succeeded"

    @pytest.mark.anyio
    async def test_push_mode_rejected_at_api_boundary(self, client):
        """Bug-6027 (sibling of Bug-5987): dry_run defaults to False, so a
        caller who omits it — or explicitly sets dry_run=False — must be
        rejected up front with a clear 501 rather than attempt a doomed
        live push."""
        conn = _make_collibra_conn()
        model = make_model()
        model.deployed_version_id = uuid.uuid4()
        project = make_project()
        db = _make_db_for_sync(model, project, conn)

        with patch("src.api.collibra.get_tenant_db", async_gen_from(db)):
            resp = await client.post(
                f"{COLLIBRA_PREFIX}/sync",
                json={"connection_id": str(conn.id)},  # dry_run omitted -> defaults False
            )
        assert resp.status_code == 501, resp.text
        assert resp.json()["detail"]["code"] == "collibra_push_not_implemented"


class TestBug9470GlossaryDescriptionPrecedence:
    """Bug-9470: governance export must prefer glossary-enriched
    effective_description over the raw description field."""

    @pytest.mark.anyio
    async def test_glossary_description_wins_over_raw_description(self):
        """When a dimension/measure has both ``description`` and
        ``effective_description`` (set by the glossary merge in the
        serialiser), the governance export node must carry the
        glossary-enriched value."""
        snap, ids = _make_exporter_snapshot()
        # Add effective_description that differs from description
        snap["dimensions"][0]["description"] = "Raw dim description"
        snap["dimensions"][0]["effective_description"] = "Glossary dim description"
        snap["measures"][0]["description"] = "Raw measure description"
        snap["measures"][0]["effective_description"] = "Glossary measure description"

        model = make_model()
        model.deployed_version_id = uuid.uuid4()
        project = make_project()
        db = _make_db_for_exporter(model, project)

        with patch(
            "src.governance_exporter.consistent_snapshot",
            AsyncMock(return_value=snap),
        ):
            graph = await build_governance_graph(
                db,
                project_id=TEST_PROJECT_ID,
                model_id=TEST_MODEL_ID,
                project_slug=project.slug,
                model_slug=model.slug,
                include_downstream_assets=False,
                # The snapshot under test is supplied through the draft path.
                export_draft=True,
            )

        dim_node = next(
            n for n in graph.nodes if n.object_id == ids["visible_dim"]
        )
        meas_node = next(
            n for n in graph.nodes if n.object_id == ids["visible_measure"]
        )
        assert dim_node.description == "Glossary dim description"
        assert meas_node.description == "Glossary measure description"

    @pytest.mark.anyio
    async def test_falls_back_to_raw_description_when_no_effective(self):
        """When no effective_description is set (old snapshots), the raw
        description must still be used."""
        snap, ids = _make_exporter_snapshot()
        snap["dimensions"][0]["description"] = "Raw dim only"
        snap["dimensions"][0].pop("effective_description", None)
        snap["measures"][0]["description"] = "Raw measure only"
        snap["measures"][0].pop("effective_description", None)

        model = make_model()
        model.deployed_version_id = uuid.uuid4()
        project = make_project()
        db = _make_db_for_exporter(model, project)

        with patch(
            "src.governance_exporter.consistent_snapshot",
            AsyncMock(return_value=snap),
        ):
            graph = await build_governance_graph(
                db,
                project_id=TEST_PROJECT_ID,
                model_id=TEST_MODEL_ID,
                project_slug=project.slug,
                model_slug=model.slug,
                include_downstream_assets=False,
                # The snapshot under test is supplied through the draft path.
                export_draft=True,
            )

        dim_node = next(
            n for n in graph.nodes if n.object_id == ids["visible_dim"]
        )
        meas_node = next(
            n for n in graph.nodes if n.object_id == ids["visible_measure"]
        )
        assert dim_node.description == "Raw dim only"
        assert meas_node.description == "Raw measure only"
