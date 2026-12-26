"""Revival plan Lane 9: a metadata property owned by a catalog is never pushed back to it."""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from shared.config.registry import _validate_metadata_authority, surfaced_for_level
from shared.model_snapshot.governance_graph import (
    GovernanceGraph,
    GovernanceNode,
    withhold_catalog_managed,
)
from src.solidatus_sync import run_solidatus_sync

from .conftest import TEST_MODEL_ID, TEST_PROJECT_ID
from .test_solidatus_collibra_sync_reliability import _db_for, _solidatus_conn

TESSALLITE_OWNS_ALL = {p: "tessallite" for p in ("description", "owner", "formula", "format")}


def _measure_graph() -> GovernanceGraph:
    return GovernanceGraph(
        nodes=[
            GovernanceNode(
                stable_key="m.revenue", object_type="measure", object_id="m1",
                label="Revenue", description="Booked revenue", owner="ann@example.com",
                properties={"name": "revenue", "expression": "SUM(amount)", "default_agg": "sum"},
            ),
        ],
        edges=[],
    )


@pytest.mark.parametrize("vendor", ["collibra", "solidatus"])
def test_calculated_dimension_formula_stays_with_its_catalogue(vendor):
    """Bug-14767: A managed dimension formula may not be sent back to its owner."""
    from src.collibra_mapper import map_graph_to_collibra
    from src.solidatus_mapper import map_graph_to_solidatus

    graph = GovernanceGraph(nodes=[GovernanceNode(
        stable_key="dimension.band", object_type="dimension", object_id="band",
        label="Band", properties={"calc_expression": "amount * 2", "name": "Band"},
    )], edges=[])
    authority = {**TESSALLITE_OWNS_ALL, "formula": vendor}
    collibra = map_graph_to_collibra(withhold_catalog_managed(graph, authority, "collibra"))
    solidatus = map_graph_to_solidatus(withhold_catalog_managed(graph, authority, "solidatus"))
    actual = {"collibra": collibra.assets[0].attributes, "solidatus": solidatus.nodes[0].properties}
    other = "solidatus" if vendor == "collibra" else "collibra"
    assert "calc_expression" not in actual[vendor]
    assert actual[vendor]["name"] == "Band"
    assert actual[other]["calc_expression"] == "amount * 2"


def test_each_property_is_withheld_only_from_its_owning_catalog():
    graph = _measure_graph()
    authority = {**TESSALLITE_OWNS_ALL, "description": "collibra", "formula": "solidatus"}

    to_collibra = withhold_catalog_managed(graph, authority, "collibra").nodes[0]
    assert to_collibra.description is None
    assert to_collibra.owner == "ann@example.com"
    assert to_collibra.properties["expression"] == "SUM(amount)"

    to_solidatus = withhold_catalog_managed(graph, authority, "solidatus").nodes[0]
    assert to_solidatus.description == "Booked revenue"
    assert "expression" not in to_solidatus.properties
    assert to_solidatus.properties["default_agg"] == "sum"

    # The source graph is untouched, and Tessallite-owned properties pass through.
    assert graph.nodes[0].description == "Booked revenue"
    assert withhold_catalog_managed(graph, TESSALLITE_OWNS_ALL, "collibra") is graph


def test_owner_authority_withholds_the_owner():
    node = withhold_catalog_managed(
        _measure_graph(), {**TESSALLITE_OWNS_ALL, "owner": "collibra"}, "collibra",
    ).nodes[0]
    assert node.owner is None and node.description == "Booked revenue"


def test_authority_settings_are_project_settings_with_three_owners():
    keys = {d.key: d for d in surfaced_for_level("project")}
    for prop in ("description", "owner", "formula", "format"):
        definition = keys[f"metadata.authority.{prop}"]
        assert definition.default == "tessallite"
        assert definition.ui_choices == ["tessallite", "collibra", "solidatus"]
    with pytest.raises(ValueError):
        _validate_metadata_authority("alation")


@pytest.mark.anyio
async def test_solidatus_push_payload_leaves_out_the_properties_it_owns():
    conn = _solidatus_conn()
    db, _added = _db_for(conn)
    captured = {}

    def _capture(graph):
        captured["node"] = graph.nodes[0]
        from src.solidatus_mapper import map_graph_to_solidatus
        return map_graph_to_solidatus(graph)

    with (
        patch("src.solidatus_sync.build_governance_graph", AsyncMock(return_value=_measure_graph())),
        patch(
            "src.governance_helpers.load_metadata_authority",
            AsyncMock(return_value={**TESSALLITE_OWNS_ALL, "description": "solidatus", "formula": "solidatus"}),
        ),
        patch("src.solidatus_sync.map_graph_to_solidatus", side_effect=_capture),
    ):
        run = await run_solidatus_sync(
            db, connection_id=conn.id, project_id=TEST_PROJECT_ID,
            model_id=TEST_MODEL_ID, dry_run=True,
        )

    assert run.status == "succeeded"
    assert captured["node"].description is None
    assert "expression" not in captured["node"].properties
    assert captured["node"].owner == "ann@example.com"


def test_collibra_payload_omits_a_description_collibra_owns():
    """T20-DEEP-AUDIT F11: a withheld description is left out of the final payload,
    not written as an empty value; a Tessallite-owned empty description still clears."""
    from shared.model_snapshot.governance_graph import catalog_managed_properties
    from src.collibra_mapper import map_graph_to_collibra

    graph = _measure_graph()
    authority = {**TESSALLITE_OWNS_ALL, "description": "collibra"}
    owned = catalog_managed_properties(authority, "collibra")
    payload = map_graph_to_collibra(withhold_catalog_managed(graph, authority, "collibra"), withheld_properties=owned)
    assert all("Description" not in asset.attributes for asset in payload.assets)
    cleared = map_graph_to_collibra(graph.model_copy(update={"nodes": [
        n.model_copy(update={"description": None}) for n in graph.nodes]}))
    assert all(asset.attributes["Description"] == "" for asset in cleared.assets)
