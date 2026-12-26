"""Tests for the cross-tenant snapshot rewriter (Phase 6)."""
from __future__ import annotations

import uuid

import pytest

from shared.model_snapshot.importer import (
    _collect_pks,
    prepare_snapshot_for_import,
)


def _u() -> str:
    """Return a fresh stringified UUID."""
    return str(uuid.uuid4())


def test_collect_pks_picks_up_every_id():
    snap = {
        "model": {"id": _u()},
        "tables": [{"id": _u()}, {"id": _u()}],
        "columns": [{"id": _u()}],
        "user_defined_attributes": [{"id": _u()}],
        "joins": [{"id": _u()}],
        "dimensions": [{"id": _u()}],
        "measures": [{"id": _u()}],
        "data_sources": [{"id": _u()}],
        "data_targets": [{"id": _u()}],
        "lineage_mappings": [{"id": _u()}],
        "hierarchies": [
            {
                "id": _u(),
                "levels": [
                    {"id": _u(), "attributes": [{"id": _u()}]},
                ],
            }
        ],
        "aggregates": [
            {
                "id": _u(),
                "columns": [{"id": _u()}],
                "refresh_policy": {"id": _u()},
            }
        ],
        "ai_scheduler_config": {"id": _u()},
        "uda_column_refs": [{"id": _u()}],
    }
    pk_map = _collect_pks(snap)
    # 1 model + 2 tables + 1 col + 1 uda + 1 join + 1 dim + 1 measure
    # + 1 source + 1 target + 1 lineage + 1 hier + 1 lvl + 1 lvl_attr
    # + 1 agg + 1 agg_col + 1 agg_policy + 1 sched + 1 uda_ref = 19
    assert len(pk_map) == 19
    # Every value should be a fresh, valid UUID string.
    for old_id, new_id in pk_map.items():
        assert new_id != old_id
        assert str(uuid.UUID(new_id)) == new_id


def test_prepare_for_import_overrides_model_id():
    old_model_id = _u()
    new_model_id = uuid.uuid4()
    snap = {"model": {"id": old_model_id, "slug": "x"}}
    rewritten, missing = prepare_snapshot_for_import(
        snap, new_model_id=new_model_id
    )
    assert rewritten["model"]["id"] == str(new_model_id)
    assert missing == []


def test_prepare_for_import_rewrites_self_referential_uuids():
    """Hierarchy levels point at columns by uuid via key_attribute_id —
    that field is NOT a SQL FK in the schema, but the rewriter must
    still replace it because it references a column id from the same
    snapshot. Calculated dimensions also carry table IDs (Bug-14217).
    """
    column_id = _u()
    dimension_id = _u()
    measure_id = _u()
    table_id = _u()
    snap = {
        "model": {"id": _u(), "default_drill_dimension_ids": [dimension_id]},
        "data_sources": [{"id": _u(), "config": {
            "suspended_time_dimensions": {dimension_id: column_id},
        }}],
        "tables": [{"id": table_id}],
        "columns": [{"id": column_id, "column_name": "country", "display_name": column_id}],
        "dimensions": [{"id": dimension_id, "source_column_id": column_id,
                        "calc_expression_tables": [table_id]}],
        "hierarchies": [
            {
                "id": _u(),
                "date_config": {"source_attribute_id": column_id,
                                "source_attribute_source": "physical_column"},
                "levels": [
                    {
                        "id": _u(),
                        "key_attribute_id": column_id,
                        "key_attribute_source": "physical_column",
                        "attributes": [
                            {
                                "id": _u(),
                                "attribute_id": column_id,
                                "attribute_source": "physical_column",
                            }
                        ],
                    }
                ],
            }
        ],
    }
    # The key relocates, while the UUID-shaped members are literal values.
    snap["schema_version"] = 19
    filters = {dimension_id: [column_id, dimension_id, measure_id], "@region": column_id}
    snap["personas"] = [{"id": _u(), "name": "Reader", "default_filters": filters}]
    snap["measures"] = [{"id": measure_id, "source_column_id": column_id}]
    snap["semantic_programs"] = [{"id": _u(), "home_measure_id": measure_id}]
    snap["aggregates"] = [{"id": _u(), "grain_keys": [{
        "source_dimension_id": dimension_id, "input_column_ids": [column_id],
    }]}]
    rewritten, _ = prepare_snapshot_for_import(
        snap, new_model_id=uuid.uuid4()
    )
    new_column_id = rewritten["columns"][0]["id"]
    new_key_attr = rewritten["hierarchies"][0]["levels"][0]["key_attribute_id"]
    new_attr_id = (
        rewritten["hierarchies"][0]["levels"][0]["attributes"][0]["attribute_id"]
    )
    # Both references should now point at the rewritten column id.
    assert new_key_attr == new_column_id
    assert new_attr_id == new_column_id
    assert rewritten["data_sources"][0]["config"]["suspended_time_dimensions"] == {
        rewritten["dimensions"][0]["id"]: new_column_id,
    }
    # Bug-12136: a caption equal to a relocated ID is still text.
    assert rewritten["columns"][0]["display_name"] == column_id
    assert rewritten["model"]["default_drill_dimension_ids"] == [rewritten["dimensions"][0]["id"]]
    table_reference, = rewritten["dimensions"][0]["calc_expression_tables"]
    assert table_reference == rewritten["tables"][0]["id"]
    assert table_reference != table_id
    # Bug-12956: calendar and aggregate JSON carriers follow destination identities.
    assert rewritten["hierarchies"][0]["date_config"]["source_attribute_id"] == new_column_id
    grain_key = rewritten["aggregates"][0]["grain_keys"][0]
    assert grain_key["source_dimension_id"] == rewritten["dimensions"][0]["id"]
    assert grain_key["input_column_ids"] == [new_column_id]
    assert rewritten["personas"][0]["default_filters"] == {
        rewritten["dimensions"][0]["id"]: [column_id, dimension_id, measure_id],
        "@region": column_id,
    }
    assert snap["personas"][0]["default_filters"] == filters
    assert rewritten["semantic_programs"][0]["home_measure_id"] == rewritten["measures"][0]["id"]
    # And the new id must differ from the original.
    assert new_column_id != column_id


@pytest.mark.parametrize("empty", [None, []])
def test_imported_drill_references_follow_destination_columns_and_ordered_joins(empty):
    column_id, dimension_id, measure_id = _u(), _u(), _u()
    join_ids = [_u(), _u()]
    snapshot = {
        "schema_version": 18,
        "model": {"id": _u()},
        "columns": [{"id": column_id, "column_name": "payment_id"}],
        "dimensions": [{"id": dimension_id, "name": "detail_columns", "source_column_id": column_id}],
        "measures": [{"id": measure_id, "source_column_id": column_id}],
        "joins": [{"id": identity} for identity in join_ids],
        "drill_through_sets": [
            {"id": _u(), "measure_id": measure_id, "detail_columns": [column_id],
             "joined_dimension_ids": [dimension_id], "source_join_path": join_ids},
            {"id": _u(), "measure_id": measure_id, "detail_columns": empty,
             "joined_dimension_ids": empty, "source_join_path": empty},
        ],
        "personas": [{"id": _u(), "default_filters": {"detail_columns": [column_id], "@path": join_ids}}],
    }
    imported, missing = prepare_snapshot_for_import(snapshot, new_model_id=uuid.uuid4())
    assert missing == []
    drill, implicit = imported["drill_through_sets"]
    assert drill["measure_id"] == imported["measures"][0]["id"]
    assert drill["detail_columns"] == [imported["columns"][0]["id"]]
    assert drill["joined_dimension_ids"] == [imported["dimensions"][0]["id"]]
    assert drill["source_join_path"] == [join["id"] for join in imported["joins"]]
    assert set(drill["source_join_path"]).isdisjoint(join_ids)
    assert drill["detail_columns"] != [column_id]
    for key in ("detail_columns", "joined_dimension_ids", "source_join_path"):
        assert implicit[key] == empty
    assert imported["personas"][0]["default_filters"] == {
        imported["dimensions"][0]["id"]: [column_id], "@path": join_ids,
    }


@pytest.mark.asyncio
async def test_legacy_filter_name_matching_an_unrelated_dimension_id_is_refused():
    from unittest.mock import AsyncMock, Mock

    from shared.model_snapshot.rehydrator import SnapshotSchemaError, _validate_imported_persona

    unrelated_id = _u()
    model_id = uuid.uuid4()
    imported, _ = prepare_snapshot_for_import({
        "schema_version": 18,
        "model": {"id": _u()},
        "dimensions": [{"id": unrelated_id, "name": "market"}],
        "personas": [{
            "id": _u(), "slug": "regional", "audience_roles": ["analyst"],
            "default_filters": {unrelated_id: "EMEA"},
        }],
    }, new_model_id=model_id)
    result = Mock()
    result.scalars.return_value.all.return_value = [imported["dimensions"][0]["id"]]
    db = AsyncMock()
    db.execute.return_value = result
    with pytest.raises(SnapshotSchemaError, match=unrelated_id):
        await _validate_imported_persona(db, model_id, imported["personas"][0])

    # Bug-17223: a parameter override is no dimension; it is checked against the model's parameters.
    persona = imported["personas"][0] | {"default_filters": {"@year": "2026"}}
    await _validate_imported_persona(db, model_id, dict(persona), parameter_types={"@year": "string"})
    with pytest.raises(SnapshotSchemaError, match="unknown parameter"):
        await _validate_imported_persona(db, model_id, dict(persona), parameter_types={})


def test_prepare_for_import_remaps_connections():
    src_conn = _u()
    tgt_conn = _u()
    snap = {
        "model": {"id": _u()},
        "data_sources": [{"id": _u(), "project_connection_id": src_conn}],
        "data_targets": [],
    }
    rewritten, missing = prepare_snapshot_for_import(
        snap,
        new_model_id=uuid.uuid4(),
        connection_mapping={src_conn: tgt_conn},
    )
    assert rewritten["data_sources"][0]["project_connection_id"] == tgt_conn
    assert missing == []


def test_prepare_for_import_reports_missing_connections():
    src_conn = _u()
    snap = {
        "model": {"id": _u()},
        "data_sources": [
            {"id": _u(), "project_connection_id": src_conn, "display_name": "analytics"}
        ],
        "data_targets": [],
    }
    rewritten, missing = prepare_snapshot_for_import(
        snap,
        new_model_id=uuid.uuid4(),
        connection_mapping={},
    )
    assert len(missing) == 1 and src_conn in missing[0] and "analytics" in missing[0]
    # The connection id should NOT have been rewritten (no mapping entry).
    assert rewritten["data_sources"][0]["project_connection_id"] == src_conn


def test_prepare_for_import_retains_explicit_destination_reference():
    """Bug-12136: unresolved required FKs are refused at installation, not erased."""
    snap = {
        "model": {"id": _u(), "llm_config_id": _u()},
    }
    rewritten, _ = prepare_snapshot_for_import(
        snap, new_model_id=uuid.uuid4()
    )
    assert rewritten["model"]["llm_config_id"] == snap["model"]["llm_config_id"]


def test_prepare_for_import_does_not_mutate_input():
    """Rebuilding the snapshot must leave the caller's bundle clean."""
    src_conn = _u()
    snap = {
        "model": {"id": _u(), "llm_config_id": _u()},
        "data_sources": [{"id": _u(), "project_connection_id": src_conn}],
    }
    original_llm = snap["model"]["llm_config_id"]
    original_conn = snap["data_sources"][0]["project_connection_id"]
    prepare_snapshot_for_import(
        snap, new_model_id=uuid.uuid4(),
        connection_mapping={src_conn: _u()},
    )
    assert snap["model"]["llm_config_id"] == original_llm
    assert snap["data_sources"][0]["project_connection_id"] == original_conn


def test_prepare_for_import_rewrites_join_fks():
    """Joins reference table and column ids — both must be remapped."""
    table_id = _u()
    column_id = _u()
    snap = {
        "model": {"id": _u()},
        "tables": [{"id": table_id}],
        "columns": [{"id": column_id, "model_table_id": table_id}],
        "joins": [
            {
                "id": _u(),
                "left_table_id": table_id,
                "right_table_id": table_id,
                "left_column_id": column_id,
                "right_column_id": column_id,
            }
        ],
    }
    rewritten, _ = prepare_snapshot_for_import(
        snap, new_model_id=uuid.uuid4()
    )
    new_table = rewritten["tables"][0]["id"]
    new_col = rewritten["columns"][0]["id"]
    j = rewritten["joins"][0]
    assert j["left_table_id"] == new_table
    assert j["right_table_id"] == new_table
    assert j["left_column_id"] == new_col
    assert j["right_column_id"] == new_col
    # And the column's model_table_id was remapped too.
    assert rewritten["columns"][0]["model_table_id"] == new_table


def test_prepare_for_import_keeps_the_diagram_layout_on_the_new_ids():
    """The diagram stores card positions under table ids and relationship
    routes under join ids; import moves both to the new ids (Bug-13743)."""
    table_id, join_id, stale_id = _u(), _u(), _u()
    position = {"x": 120, "y": 40, "pinned": True}
    route = {"waypoints": [{"x": 10, "y": 20}], "pathing": "orthogonal"}
    snap = {
        "model": {
            "id": _u(),
            "canvas_layout": {
                "tables": {table_id: position, stale_id: {"x": 0, "y": 0}},
                "edges": {join_id: route},
            },
        },
        "tables": [{"id": table_id}],
        "joins": [{"id": join_id, "left_table_id": table_id, "right_table_id": table_id}],
    }
    rewritten, _ = prepare_snapshot_for_import(snap, new_model_id=uuid.uuid4())
    layout = rewritten["model"]["canvas_layout"]
    new_table = rewritten["tables"][0]["id"]
    new_join = rewritten["joins"][0]["id"]
    assert new_table != table_id and new_join != join_id
    assert layout["tables"] == {new_table: position, stale_id: {"x": 0, "y": 0}}
    assert layout["edges"] == {new_join: route}


def test_prepare_for_import_rewrites_aggregate_children():
    """Aggregate columns reference measure id; refresh_policy references
    aggregate_definition_id."""
    measure_id = _u()
    agg_id = _u()
    snap = {
        "model": {"id": _u()},
        "measures": [{"id": measure_id}],
        "aggregates": [
            {
                "id": agg_id,
                "columns": [
                    {"id": _u(), "measure_id": measure_id, "aggregate_definition_id": agg_id}
                ],
                "refresh_policy": {
                    "id": _u(),
                    "aggregate_definition_id": agg_id,
                },
            }
        ],
    }
    rewritten, _ = prepare_snapshot_for_import(
        snap, new_model_id=uuid.uuid4()
    )
    new_measure = rewritten["measures"][0]["id"]
    new_agg = rewritten["aggregates"][0]["id"]
    agg_col = rewritten["aggregates"][0]["columns"][0]
    policy = rewritten["aggregates"][0]["refresh_policy"]
    assert agg_col["measure_id"] == new_measure
    assert agg_col["aggregate_definition_id"] == new_agg
    assert policy["aggregate_definition_id"] == new_agg
